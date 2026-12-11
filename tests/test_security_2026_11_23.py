"""1.4.0 — the 2026-11-23 security review's Kiwix items.

* M8: the house's "forget" reaches the History (an event, when the core
  has it) and History is never kept longer than the house keeps voice
  history (when the core lets a plugin read that);
* L59: the open status read carries no server row; household reads
  never show credentials from the external URL;
* L60: same-origin redirects only, a body cap, request logs without the
  question, and a small allowance for household-token lookups;
* L61: the install warning no longer promises questions stay local.
"""

from __future__ import annotations

import logging
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from domovoi_plugin_kiwix import client as client_mod
from domovoi_plugin_kiwix import core as core_mod
from domovoi_plugin_kiwix import history, server
from domovoi_plugin_kiwix.client import KiwixClient, path_shape
from domovoi_plugin_kiwix.public import public_server, public_url
from tests.conftest import make_settings, requires_db

ROOT = Path(__file__).resolve().parents[1]


# ─── L59: what household and open reads show of the server ──────────────


@pytest.mark.parametrize("url, want", [
    ("https://alex:hunter2@kiwix.example:8443/lib/", "https://kiwix.example:8443/lib/"),
    ("http://token@192.168.1.20/", "http://192.168.1.20/"),
    ("http://[::1]:9467/", "http://[::1]:9467/"),
    ("https://kiwix.example/", "https://kiwix.example/"),
    ("", ""),
    (None, None),
])
def test_public_url_takes_out_credentials(url, want) -> None:
    assert public_url(url) == want


def test_the_server_card_has_no_folder_and_no_credentials() -> None:
    from datetime import datetime, timezone

    row = {
        "id": 1, "managed": False, "status": "online",
        "external_url": "https://alex:hunter2@kiwix.example/",
        "archive_folder": "/home/alex/Kiwix/zims",
        "zims_signature": "abc", "last_checked_at": datetime(2026, 11, 23, tzinfo=timezone.utc),
    }
    card = public_server(row)
    assert card["external_url"] == "https://kiwix.example/"
    assert "archive_folder" not in card and "zims_signature" not in card and "id" not in card
    assert card["last_checked_at"].startswith("2026-11-23")


def test_the_open_state_read_carries_no_server_row(stub_sdk, monkeypatch) -> None:
    async def row(sdk):
        return {"archive_folder": "/home/alex/Kiwix/zims", "external_url": "https://a:b@x/"}

    monkeypatch.setattr(core_mod.server, "read_row", row)
    app = FastAPI()
    app.include_router(core_mod._build_core_router(stub_sdk), prefix="/v1/plugins/kiwix")
    body = TestClient(app).get("/v1/plugins/kiwix/state").json()
    assert "server" not in body
    assert "/home/alex" not in str(body) and "a:b@" not in str(body)


# ─── L60: redirects, size, logs, allowance ───────────────────────────────


class _StreamResp:
    def __init__(self, status, body=b"", headers=None):
        self.status_code = status
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self._body = body
        self.encoding = "utf-8"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_bytes(self):
        for i in range(0, len(self._body), 4096):
            yield self._body[i:i + 4096]


class _StreamHttp:
    """A client double with ``stream`` (the real client's shape)."""

    def __init__(self, routes, seen):
        self.routes, self.seen = routes, seen

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def stream(self, method, url, params=None):
        self.seen.append(url)
        for prefix, resp in self.routes.items():
            if url.startswith(prefix):
                return resp
        return _StreamResp(404)


def _client(routes, kwargs_seen=None):
    seen: list = []

    def factory(**kw):
        if kwargs_seen is not None:
            kwargs_seen.append(kw)
        return _StreamHttp(routes, seen)

    return KiwixClient(factory, "http://127.0.0.1:9467"), seen


async def test_a_redirect_on_the_same_server_is_followed() -> None:
    kw: list = []
    c, seen = _client({
        "http://127.0.0.1:9467/raw/wiki/content/A/Old": _StreamResp(
            301, headers={"Location": "/raw/wiki/content/A/New"}),
        "http://127.0.0.1:9467/raw/wiki/content/A/New": _StreamResp(200, b"<p>bread</p>"),
    }, kw)
    assert await c.raw_content("wiki", "A/Old") == "<p>bread</p>"
    assert len(seen) == 2
    assert kw and all(k.get("follow_redirects") is False for k in kw)


async def test_a_redirect_to_another_host_is_not_followed(caplog) -> None:
    c, seen = _client({
        "http://127.0.0.1:9467/raw/": _StreamResp(
            302, headers={"Location": "https://elsewhere.example/steal"}),
    })
    with caplog.at_level(logging.WARNING, logger=client_mod.__name__):
        assert await c.raw_content("wiki", "A/Secret_question") is None
    assert seen == ["http://127.0.0.1:9467/raw/wiki/content/A/Secret_question"]
    assert "another host" in caplog.text and "Secret_question" not in caplog.text


async def test_a_redirect_loop_stops() -> None:
    c, seen = _client({
        "http://127.0.0.1:9467/raw/": _StreamResp(
            302, headers={"Location": "/raw/wiki/content/A/Again"}),
    })
    assert await c.raw_content("wiki", "A/Again") is None
    assert len(seen) == client_mod.MAX_REDIRECTS + 1


async def test_an_answer_over_its_cap_is_not_read() -> None:
    big = _StreamResp(200, b"x" * 20_000)
    c, _ = _client({"http://127.0.0.1:9467/raw/": big})
    assert await c._get("/raw/wiki/content/A/Huge", cap=10_000) is None
    assert (await c._get("/raw/wiki/content/A/Huge", cap=30_000)).text == "x" * 20_000
    declared = _StreamResp(200, b"x", headers={"Content-Length": "999999999"})
    c2, _ = _client({"http://127.0.0.1:9467/raw/": declared})
    assert await c2.raw_content("wiki", "A/Huge") is None


def test_request_logs_carry_the_shape_not_the_question(caplog) -> None:
    KiwixClient(lambda **kw: None, "http://127.0.0.1:9467")
    lg = logging.getLogger("httpx")
    with caplog.at_level(logging.INFO, logger="httpx"):
        lg.info('HTTP Request: %s %s "%s %d %s"', "GET",
                "http://127.0.0.1:9467/raw/wiki/content/A/Chest_pain?x=1",
                "HTTP/1.1", 200, "OK")
        lg.info('HTTP Request: %s %s "%s %d %s"', "GET",
                "http://127.0.0.1:9467/search?pattern=chest+pain&books.id=u",
                "HTTP/1.1", 200, "OK")
        lg.info('HTTP Request: %s %s "%s %d %s"', "GET",
                "https://other.example/page?q=kept", "HTTP/1.1", 200, "OK")
    assert "Chest_pain" not in caplog.text and "chest+pain" not in caplog.text
    assert "/raw/wiki/content/…" in caplog.text and "/search?…" in caplog.text
    assert "other.example/page?q=kept" in caplog.text


def test_path_shape() -> None:
    assert path_shape("/raw/wiki/content/A/X") == "/raw/wiki/content/…"
    assert path_shape("/catalog/v2/entries") == "/catalog/v2/entries"


def test_household_lookups_have_an_allowance(stub_sdk, monkeypatch) -> None:
    calls = []

    async def perform(sdk, query, room_id=None, origin=""):
        calls.append(query)
        return "nothing found"

    monkeypatch.setattr(core_mod.answers, "perform", perform)
    monkeypatch.setattr(core_mod, "LOOKUPS_PER_MINUTE", 3)
    app = FastAPI()
    app.include_router(core_mod._build_core_router(stub_sdk), prefix="/v1/plugins/kiwix")
    c = TestClient(app)
    codes = [c.post("/v1/plugins/kiwix/lookup", json={"query": "q"}).status_code
             for _ in range(4)]
    assert codes == [200, 200, 200, 429] and len(calls) == 3


# ─── M8: forget and retention ────────────────────────────────────────────


@pytest.mark.parametrize("own, host, want", [
    (30, None, 30), (0, None, 0), (120, None, 120),
    (30, "90", 30), (120, "90", 90), (0, "30", 30), (0, "forever", 0),
    (400, "365", 365), (10, "nonsense", 10),
])
def test_retention_never_outlasts_the_houses_voice_history(stub_sdk, own, host, want) -> None:
    stub_sdk.config = make_settings(lookup_retention_days=own)
    stub_sdk.core_config = SimpleNamespace(voice_history_keep=host) if host else SimpleNamespace()
    assert history.retention_days(stub_sdk) == want


def test_a_core_without_the_event_is_left_alone() -> None:
    class Events:
        def subscribe(self, event, cb):
            raise ValueError(f"unknown core event {event!r}")

    assert history.follow_forget(SimpleNamespace(events=Events())) is False


def test_a_core_with_the_event_gets_a_subscriber() -> None:
    got = []

    class Events:
        def subscribe(self, event, cb):
            got.append((event, cb))

    assert history.follow_forget(SimpleNamespace(events=Events())) is True
    assert got[0][0] == "core.voice_history_deleted"


@requires_db
@pytest.mark.asyncio
async def test_forget_deletes_one_persons_lookups_or_every_voice_lookup(live_sdk) -> None:
    await server.ensure_row(live_sdk)
    async with live_sdk.db.session_scope() as s:
        await s.execute(text(
            "INSERT INTO kiwix_lookups (question, origin, person_id) VALUES "
            "('a', 'voice', 7), ('b', 'chat', 7), ('c', 'voice', 8), "
            "('d', 'voice', NULL), ('e', 'web', NULL)"
        ))

    async def left():
        async with live_sdk.db.session_scope() as s:
            rows = (await s.execute(text(
                "SELECT question FROM kiwix_lookups ORDER BY question"))).all()
        return [r[0] for r in rows]

    # the event as the bus delivers it
    handlers = []
    live_sdk.events = SimpleNamespace(subscribe=lambda e, cb: handlers.append(cb))
    assert history.follow_forget(live_sdk)
    await handlers[0](SimpleNamespace(payload={"person_id": 7}))
    assert await left() == ["c", "d", "e"]
    await handlers[0](SimpleNamespace(payload={"person_id": None}))
    assert await left() == ["e"]
    assert ("lookups_changed", "forgotten") in live_sdk.realtime.notified


@requires_db
@pytest.mark.asyncio
async def test_reaping_uses_the_houses_shorter_keep(live_sdk) -> None:
    await server.ensure_row(live_sdk)
    live_sdk.config = make_settings(lookup_retention_days=0)
    live_sdk.core_config = SimpleNamespace(voice_history_keep="30")
    async with live_sdk.db.session_scope() as s:
        await s.execute(text(
            "INSERT INTO kiwix_lookups (question, created_at) VALUES "
            "('old', NOW() - interval '40 days'), ('new', NOW())"
        ))
    assert await server.reap_lookups(live_sdk) == 1


# ─── L61 / M8: what the install warning says ─────────────────────────────


def test_the_install_warning_is_honest() -> None:
    manifest = tomllib.loads((ROOT / "domovoi-plugin.toml").read_text(encoding="utf-8"))
    text_ = " ".join(manifest["permissions"]["warnings"]) + manifest["plugin"]["description"]
    assert "never leave" not in text_
    assert "sent to that server" in text_
    assert "forget me" in text_


def test_the_retention_setting_promises_nothing_the_house_overrides() -> None:
    """No misleading controls: on a 1.5.0 house the voice-history keep
    caps History, so the setting can't say 0 keeps lookups forever."""
    from domovoi_plugin_kiwix.settings import KIWIX_FIELDSPECS

    (spec,) = [f for f in KIWIX_FIELDSPECS if f.name == "lookup_retention_days"]
    assert "forever" not in spec.help
    assert "never longer than Domovoi keeps voice history" in spec.help
