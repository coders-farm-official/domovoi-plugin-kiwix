"""Lookup History (1.3.0): every lookup is recorded, failures included,
with what was searched and why it was decided; the History tab's read
filters and pages it; only admins see who asked; rows go after the
retention window; a wrong answer can be flagged; an admin can clear it
all; a dry run re-runs a past search without a row.

The live tier (requires_db) with a programmable Kiwix client double;
the routes run behind the real tier gate (``webkit.enforce_route_tier``)
with ``admin_auth``'s database primitives replaced by an in-memory
household: one admin Bearer, one household token.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from domovoi import admin_auth, webkit
from domovoi.sdk.facade import PluginDB

from domovoi_plugin_kiwix import answers, history, lookup_source, server
from domovoi_plugin_kiwix import core as core_mod
from domovoi_plugin_kiwix import web as web_mod
from domovoi_plugin_kiwix.client import SearchHit, SearchRefused
from domovoi_plugin_kiwix.handlers.kiwix import KiwixHandler

from tests.conftest import make_settings, requires_db

pytestmark = requires_db

TOKEN = "household-token-for-the-history-tests"
ADMIN = "admin-bearer-for-the-history-tests"
HOUSEHOLD = {admin_auth.DEVICE_TOKEN_HEADER: TOKEN}
AS_ADMIN = {"Authorization": f"Bearer {ADMIN}"}

ARTICLE = "<p>Sourdough is bread. It ferments for a long time. It is old.</p>"


def _hit(n: int, book: str = "wikipedia_en") -> SearchHit:
    return SearchHit(title=f"Sourdough {n}", book=book, path=f"A/Sourdough_{n}",
                     snippet=f"snippet {n} " + "x" * 400)


class FakeKiwix:
    """Programmable KiwixClient double: ``answers`` is one entry per
    /search call (a list of hits, None for no answer, or an exception)."""

    base_url = "http://127.0.0.1:9467"

    def __init__(self) -> None:
        self.answers: list[Any] = []
        self.html: str | None = ARTICLE
        self.searched: list[tuple[str, list[str]]] = []
        self.suggestions: dict[str, list[dict]] = {}

    async def search(self, pattern, *, book_ids, page_length=10):
        self.searched.append((pattern, list(book_ids)))
        got = self.answers.pop(0) if self.answers else []
        if isinstance(got, Exception):
            raise got
        return got

    async def suggest(self, book, term, count=5):
        return self.suggestions.get(book, [])

    async def raw_content(self, book, path):
        return self.html


@pytest.fixture
async def shelf(live_sdk, monkeypatch):
    """Five books: two English with an index (the cap lets one in), one
    in several languages, one without an index, one French."""
    live_sdk.config = make_settings(
        zim_dir=live_sdk.config.zim_dir, search_max_books=1, search_langs="eng",
    )
    live_sdk.core_config = SimpleNamespace(use_stubs=True, ai_features=True)
    async with live_sdk.db.session_scope() as s:
        for uuid, name, title, lang, fts, size in (
            ("u1", "wikipedia_en", "Wikipedia", "eng", True, 500),
            ("u2", "wikimed_en", "WikiMed", "eng", True, 400),
            ("u3", "ted_multi", "TED", "eng,fra,ara", True, 300),
            ("u4", "noindex_en", "No Index", "eng", False, 200),
            ("u5", "wikipedia_fr", "Wikipédia", "fra", True, 100),
        ):
            await s.execute(
                text("INSERT INTO kiwix_zims (uuid, name, title, language, has_fts, size_bytes) "
                     "VALUES (:u, :n, :t, :l, :f, :s)"),
                {"u": uuid, "n": name, "t": title, "l": lang, "f": fts, "s": size},
            )
    fake = FakeKiwix()
    monkeypatch.setattr(server, "local_client", lambda sdk: fake)
    return fake


async def _rows(sdk) -> list[dict[str, Any]]:
    async with sdk.db.session_scope() as s:
        rows = (await s.execute(text("SELECT * FROM kiwix_lookups ORDER BY id"))).mappings().all()
    return [dict(r) for r in rows]


async def _one(sdk) -> dict[str, Any]:
    rows = await _rows(sdk)
    assert len(rows) == 1, rows
    return rows[0]


# ─── what the search plan says about the books (no DB needed) ─────────────


def test_explain_books_names_every_skip() -> None:
    rows = [
        {"uuid": "u1", "name": "a", "language": "eng", "has_fts": True},
        {"uuid": "u2", "name": "b", "language": "eng", "has_fts": True},
        {"uuid": "u3", "name": "c", "language": "eng,fra", "has_fts": True},
        {"uuid": "u4", "name": "d", "language": "eng", "has_fts": False},
        {"uuid": "u5", "name": "e", "language": "spa", "has_fts": True},
        {"uuid": "", "name": "f", "language": "eng", "has_fts": True},
    ]
    groups, skipped = server.explain_books(rows, ["eng"], 1)
    assert [(g["language"], [b["uuid"] for b in g["books"]]) for g in groups] == [("eng", ["u1"])]
    assert {s["name"]: s["reason"] for s in skipped} == {
        "b": "over search_max_books (1)",
        "c": "skipped: several languages",
        "d": "no full-text index",
        "e": "not in the search languages (spa)",
        "f": "no book id in the catalog",
    }
    # plan_searches is built on the same rules.
    assert server.plan_searches([("u1", "eng"), ("u2", "eng"), ("u3", "eng,fra")], ["eng"], 1) == [["u1"]]


# ─── every request is recorded, failures included ─────────────────────────


async def test_success_records_the_whole_trace(live_sdk, shelf) -> None:
    shelf.answers = [[_hit(n) for n in range(8)]]
    result = await answers.perform(live_sdk, "sourdough", room_id="kitchen",
                                   origin="voice", asked="look up sourdough",
                                   person_id=7)
    assert isinstance(result, answers.Lookup) and result.lookup_id
    row = await _one(live_sdk)
    assert row["question"] == "look up sourdough"
    assert row["search_pattern"] == "sourdough"
    assert (row["room_id"], row["origin"], row["person_id"]) == ("kitchen", "voice", 7)
    assert row["status"] == "summarizing"
    assert row["decision"] == "top full-text match"
    assert row["decision_reason"] == "first of 8 full-text hits in the eng group"
    assert row["answer"] == answers.voice_text(result, promise=True)
    assert row["extract"].startswith("Sourdough is bread")
    assert (row["book_name"], row["article_path"]) == ("wikipedia_en", "A/Sourdough_0")
    assert row["search_ms"] >= 0 and row["fetch_ms"] >= 0

    books = row["books"]
    (group,) = books["groups"]
    assert group["language"] == "eng" and group["outcome"] == "8 hits"
    assert group["books"] == [{"uuid": "u1", "name": "wikipedia_en", "title": "Wikipedia"}]
    assert {s["name"]: s["reason"] for s in books["skipped"]} == {
        "wikimed_en": "over search_max_books (1)",
        "ted_multi": "skipped: several languages",
        "noindex_en": "no full-text index",
        "wikipedia_fr": "not in the search languages (fra)",
    }
    cands = row["candidates"]
    assert len(cands) == answers.CANDIDATE_CAP == 5
    assert cands[0]["book_uuid"] == "u1" and cands[0]["path"] == "A/Sourdough_0"
    assert len(cands[0]["snippet"]) == answers.SNIPPET_CAP


async def test_no_library_configured_is_recorded(live_sdk, monkeypatch) -> None:
    monkeypatch.setattr(server, "local_client", lambda sdk: None)
    msg = await answers.perform(live_sdk, "mars", room_id="den", origin="voice")
    assert msg == answers.NO_LIBRARY
    row = await _one(live_sdk)
    assert row["status"] == "error"
    assert row["decision"] == "nothing searched"
    assert row["decision_reason"].startswith("no library configured")
    assert row["answer"] == answers.NO_LIBRARY


async def test_no_searchable_archives_is_recorded(live_sdk, shelf) -> None:
    live_sdk.config = make_settings(zim_dir=live_sdk.config.zim_dir, search_langs="deu")
    msg = await answers.perform(live_sdk, "mars", room_id=None, origin="web")
    assert msg == answers.NO_ARCHIVES
    row = await _one(live_sdk)
    assert row["status"] == "error"
    assert row["decision_reason"] == "no searchable archives (5 books on the shelf, all skipped)"
    assert shelf.searched == []


async def test_server_not_answering_is_recorded(live_sdk, shelf) -> None:
    shelf.answers = [None]
    msg = await answers.perform(live_sdk, "mars", room_id=None, origin="chat")
    assert msg == answers.NOT_ANSWERING
    row = await _one(live_sdk)
    assert (row["status"], row["decision"]) == ("error", "server not answering")
    assert row["books"]["groups"][0]["outcome"] == "no answer from the server"


async def test_refused_search_is_recorded_with_kiwix_detail(live_sdk, shelf) -> None:
    shelf.answers = [SearchRefused(400, "Two or more books in different languages")]
    msg = await answers.perform(live_sdk, "mars", room_id="den", origin="voice")
    assert msg == answers.REFUSED
    row = await _one(live_sdk)
    assert row["status"] == "refused"
    assert row["decision"] == "refused by server"
    assert row["decision_reason"] == "Kiwix said: Two or more books in different languages"
    assert row["books"]["groups"][0]["outcome"].startswith("refused by server:")


async def test_no_results_is_recorded(live_sdk, shelf) -> None:
    shelf.answers = [[]]
    msg = await answers.perform(live_sdk, "the void", room_id=None, origin="web")
    assert "doesn't seem to cover the void" in msg
    row = await _one(live_sdk)
    assert (row["status"], row["decision"]) == ("no_results", "no results")
    assert row["decision_reason"] == ("no full-text match in 1 book; the title-suggest "
                                      "fallback is off")
    assert row["candidates"] == []


async def test_title_suggest_fallback_is_named(live_sdk, shelf) -> None:
    live_sdk.config = make_settings(zim_dir=live_sdk.config.zim_dir, search_max_books=1,
                                    suggest_fallback=True)
    shelf.answers = [[]]
    shelf.suggestions = {"wikipedia_en": [{"label": "Sourdough", "path": "/A/Sourdough"}]}
    result = await answers.perform(live_sdk, "sourdough", room_id=None, origin="web")
    assert isinstance(result, answers.Lookup)
    row = await _one(live_sdk)
    assert row["decision"] == "title-suggest fallback"
    assert row["books"]["suggest"] == [{"book": "wikipedia_en", "outcome": "suggested a title"}]


async def test_unreadable_article_is_recorded(live_sdk, shelf) -> None:
    shelf.answers = [[_hit(1)]]
    shelf.html = None
    msg = await answers.perform(live_sdk, "sourdough", room_id="den", origin="voice")
    assert msg == answers.UNREADABLE
    row = await _one(live_sdk)
    assert row["status"] == "unreadable"
    assert "couldn't give the article wikipedia_en/A/Sourdough_1" in row["decision_reason"]
    assert row["article_path"] == "A/Sourdough_1"
    assert row["fetch_ms"] is not None


async def test_summary_records_model_and_time(live_sdk, shelf, monkeypatch) -> None:
    shelf.answers = [[_hit(1)]]
    result = await answers.perform(live_sdk, "sourdough", room_id="den", origin="voice")

    async def fake_summarize(sdk, lookup):
        return "It is tangy fermented bread."

    async def offline(room_id, text_):
        return False

    monkeypatch.setattr(answers, "summarize", fake_summarize)
    monkeypatch.setattr(live_sdk.speech, "announce", offline)
    answers.summarize_soon(live_sdk, result, "den")
    for _ in range(200):
        row = await _one(live_sdk)
        if row["status"] == "done" and "announced" in (row["decision_reason"] or ""):
            break
        await asyncio.sleep(0.01)
    assert row["summary"] == "It is tangy fermented bread."
    assert row["summary_model"] == "llama3.2:3b"
    assert row["summary_ms"] is not None
    assert "the summary wasn't announced: den was offline" in row["decision_reason"]


async def test_a_history_write_that_fails_never_fails_the_lookup(live_sdk, shelf, monkeypatch) -> None:
    async def broken(sdk, **kw):
        raise RuntimeError("db down")

    monkeypatch.setattr(answers, "_record", broken)
    shelf.answers = [[_hit(1)]]
    result = await answers.perform(live_sdk, "sourdough", room_id=None, origin="web")
    assert isinstance(result, answers.Lookup) and result.lookup_id == 0


async def test_voice_handler_records_asked_words_and_person(live_sdk, shelf) -> None:
    shelf.answers = [[_hit(1)]]
    live_sdk.config = make_settings(zim_dir=live_sdk.config.zim_dir, summarize_enabled=False)
    handler = KiwixHandler(live_sdk)
    ctx = SimpleNamespace(session_id=None, room_id="office", person_id=3)
    phrase = "look up sourdough"
    m, method = next((p.match(phrase), fn) for p, fn in handler.fast_paths if p.match(phrase))
    resp = await method(handler, m, ctx, None)
    row = await _one(live_sdk)
    assert row["question"] == "look up sourdough" and row["search_pattern"] == "sourdough"
    assert row["person_id"] == 3 and row["origin"] == "voice"
    assert row["answer"] == resp.text


async def test_chat_tool_records_the_returned_text(live_sdk, shelf) -> None:
    shelf.answers = [[_hit(1)]]
    resp = await KiwixHandler(live_sdk).execute_from_tool(
        {"query": "sourdough"}, SimpleNamespace(session_id=None, room_id=None), None)
    row = await _one(live_sdk)
    assert row["origin"] == "chat" and row["person_id"] is None
    assert row["answer"] == resp.text and "[Source: wikipedia_en" in row["answer"]


async def test_lookup_source_records_nothing(live_sdk, shelf) -> None:
    """Only chats ask the lookup source, and a chat is private (core
    1.5.0): since 1.4.3 neither its search nor its read is kept
    (security round 7, R7-KIWIX-1)."""
    shelf.answers = [[_hit(1), _hit(2)]]
    src = lookup_source.KiwixLookupSource(live_sdk)
    hits = await src.search("sourdough", limit=3)
    assert [h.id for h in hits] == ["wikipedia_en/A/Sourdough_1", "wikipedia_en/A/Sourdough_2"]
    doc = await src.fetch("wikipedia_en/A/Sourdough_2")
    assert doc is not None and "Sourdough is bread" in doc.text
    assert await _rows(live_sdk) == []
    assert live_sdk.realtime.notified == []


async def test_lookup_source_failures_record_nothing(live_sdk, shelf, monkeypatch) -> None:
    shelf.answers = [SearchRefused(400, "mixed languages")]
    src = lookup_source.KiwixLookupSource(live_sdk)
    assert await src.search("mars") == []
    shelf.base_url = "http://203.0.113.5:9467"     # not on this network
    assert await src.search("mars") == []
    assert await _rows(live_sdk) == []


# ─── the routes: History read, privacy split, flag, clear, dry run ────────


@pytest.fixture
def household(monkeypatch):
    """Admin set up (so no pre-setup grace): one admin Bearer, one
    household token."""
    admin_auth.DEVICE_TOKEN_BACKOFF.reset()

    @asynccontextmanager
    async def scope():
        yield object()

    async def has_admin_auth(_s):
        return True

    async def validate_token(_s, token, *a, **k):
        return token == ADMIN

    async def validate_cookie(_s, cookie):
        return False

    async def validate_device_token(_s, candidate):
        return candidate == TOKEN

    monkeypatch.setattr(admin_auth, "session_scope", scope)
    monkeypatch.setattr(admin_auth, "has_admin_auth", has_admin_auth)
    monkeypatch.setattr(admin_auth, "validate_token", validate_token)
    monkeypatch.setattr(admin_auth, "validate_cookie", validate_cookie)
    monkeypatch.setattr(admin_auth, "validate_device_token", validate_device_token)
    yield
    admin_auth.DEVICE_TOKEN_BACKOFF.reset()


class _Core:
    """The web hop's core client, answering from the real core router."""

    def __init__(self, core_client: TestClient) -> None:
        self.client = core_client

    async def get(self, path, *, params=None):
        return {"docker_available": True}

    async def post_admin(self, path, *, json=None, request=None, forward_auth=True):
        headers = {}
        for h in ("authorization", "x-device-token"):
            if request is not None and request.headers.get(h):
                headers[h] = request.headers[h]
        resp = self.client.post(f"/v1/plugins/kiwix/{path}", json=json, headers=headers)
        if resp.status_code >= 400:
            from fastapi import HTTPException

            raise HTTPException(status_code=resp.status_code, detail=resp.json().get("detail"))
        return resp.json()


class _Ctx:
    def __init__(self, core) -> None:
        self.slug = "kiwix"
        self.db_session_scope = PluginDB("kiwix").session_scope
        self.core = core
        self.routers: list = []

    def add_router(self, router) -> None:
        self.routers.append(router)


def _gated(router, prefix: str) -> TestClient:
    app = FastAPI()
    app.include_router(router, prefix=prefix, dependencies=[Depends(webkit.enforce_route_tier)])
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def clients(live_sdk, household):
    core = _gated(core_mod._build_core_router(live_sdk), "/v1/plugins/kiwix")
    ctx = _Ctx(_Core(core))
    web_mod.register_web(ctx)
    return core, _gated(ctx.routers[0], "/api/plugins/kiwix")


async def _seed(sdk, rows: list[dict[str, Any]]) -> list[int]:
    ids = []
    async with sdk.db.session_scope() as s:
        for r in rows:
            r = {"origin": "voice", "status": "done", "room_id": None, "book_name": None,
                 "candidates": None, "person_id": None, "age_days": 0, **r}
            ids.append((await s.execute(text(
                "INSERT INTO kiwix_lookups (question, search_pattern, origin, status, room_id, "
                "book_name, candidates, person_id, created_at) VALUES (:q, :q, :origin, :status, "
                ":room_id, :book_name, CAST(:candidates AS JSONB), :person_id, "
                "NOW() - make_interval(days => :age_days)) RETURNING id"),
                {**r, "candidates": json.dumps(r["candidates"]) if r["candidates"] else None},
            )).scalar())
    return ids


def _get(web, params=None, headers=HOUSEHOLD):
    return web.get("/api/plugins/kiwix/history", params=params or {}, headers=headers)


async def test_history_needs_a_household_credential(live_sdk, clients) -> None:
    _, web = clients
    assert _get(web, headers={}).status_code == 401


async def test_only_admins_see_who_asked(live_sdk, clients) -> None:
    _, web = clients
    await _seed(live_sdk, [{"q": "mars", "room_id": "den", "person_id": 4}])
    household = _get(web).json()
    assert household["admin"] is False
    (item,) = household["items"]
    assert "person_id" not in item
    assert (item["room_id"], item["origin"]) == ("den", "voice")

    admin = _get(web, headers=AS_ADMIN).json()
    assert admin["admin"] is True
    assert admin["items"][0]["person_id"] == 4
    # The overview feed (and its realtime snapshot) never carries it.
    async with live_sdk.db.session_scope() as s:
        assert all("person_id" not in r for r in await web_mod._read_lookups(s))


async def test_history_filters_and_pages(live_sdk, clients) -> None:
    _, web = clients
    await _seed(live_sdk, [
        {"q": "old", "room_id": "den", "age_days": 10},
        {"q": "kitchen ok", "room_id": "kitchen", "book_name": "wikipedia_en"},
        {"q": "kitchen miss", "room_id": "kitchen", "status": "no_results"},
        {"q": "via candidate", "status": "refused",
         "candidates": [{"book": "wikimed_en", "path": "A/X"}]},
        {"q": "dash", "origin": "web"},
    ])
    qs = lambda **p: [i["question"] for i in _get(web, p).json()["items"]]  # noqa: E731
    assert qs(room="kitchen") == ["kitchen miss", "kitchen ok"]
    assert qs(status="no_results") == ["kitchen miss"]
    assert qs(book="wikipedia_en") == ["kitchen ok"]
    assert qs(book="wikimed_en") == ["via candidate"]
    assert qs(origin="web") == ["dash"]
    assert "old" not in qs(since=(datetime.now(timezone.utc) - timedelta(days=1)).isoformat())
    assert qs(until=(datetime.now(timezone.utc) - timedelta(days=5)).isoformat()) == ["old"]
    assert set(qs(room="-")) == {"via candidate", "dash"}
    assert _get(web, {"status": "bogus"}).status_code == 400

    first = _get(web, {"limit": 2}).json()
    assert first["total"] == 5 and first["has_more"]
    assert first["facets"]["rooms"] == ["den", "kitchen"]
    assert "wikipedia_en" in first["facets"]["books"]
    assert [i["question"] for i in first["items"]] == ["dash", "via candidate"]
    # A lookup recorded meanwhile doesn't shift the next page.
    await _seed(live_sdk, [{"q": "newer"}])
    second = _get(web, {"limit": 2, "cursor": first["next_cursor"]}).json()
    assert [i["question"] for i in second["items"]] == ["kitchen miss", "kitchen ok"]
    third = _get(web, {"limit": 2, "cursor": second["next_cursor"]}).json()
    assert [i["question"] for i in third["items"]] == ["old"]
    assert third["has_more"] is False and third["next_cursor"] is None
    assert _get(web, {"cursor": "nonsense"}).status_code == 400


async def test_wrong_answer_flag(live_sdk, clients) -> None:
    _, web = clients
    (lid,) = await _seed(live_sdk, [{"q": "mars"}])
    url = f"/api/plugins/kiwix/history/{lid}/wrong"
    assert web.post(url, json={"note": "x"}).status_code == 401
    resp = web.post(url, json={"wrong": True, "note": "  it read about the candy bar  "},
                    headers=HOUSEHOLD)
    assert resp.status_code == 200, resp.text
    assert resp.json()["wrong_note"] == "it read about the candy bar"
    (item,) = _get(web, {"wrong": "true"}).json()["items"]
    assert item["wrong"] is True and item["wrong_at"]
    assert web.post(url, json={"note": "y" * 501}, headers=HOUSEHOLD).status_code == 422

    web.post(url, json={"wrong": False}, headers=HOUSEHOLD)
    assert _get(web, {"wrong": "true"}).json()["items"] == []
    item = _get(web).json()["items"][0]
    assert item["wrong_note"] is None and item["wrong_at"] is None
    assert web.post("/api/plugins/kiwix/history/999999/wrong", json={},
                    headers=HOUSEHOLD).status_code == 404


async def test_clear_all_is_admin_only(live_sdk, clients) -> None:
    core, web = clients
    await _seed(live_sdk, [{"q": "a"}, {"q": "b"}])
    assert web.post("/api/plugins/kiwix/history/clear", headers=HOUSEHOLD).status_code in (401, 403)
    assert core.post("/v1/plugins/kiwix/history/clear", headers=HOUSEHOLD).status_code in (401, 403)
    assert len(await _rows(live_sdk)) == 2
    resp = web.post("/api/plugins/kiwix/history/clear", headers=AS_ADMIN)
    assert resp.status_code == 200 and resp.json()["deleted"] == 2
    assert await _rows(live_sdk) == []
    assert ("lookups_changed", "cleared") in live_sdk.realtime.notified


async def test_dry_run_reruns_without_a_row(live_sdk, shelf, clients) -> None:
    _, web = clients
    shelf.answers = [[]]
    await answers.perform(live_sdk, "sourdough", room_id="den", origin="voice")
    (row,) = await _rows(live_sdk)
    assert row["status"] == "no_results"

    shelf.answers = [[_hit(1), _hit(2)]]
    resp = web.post(f"/api/plugins/kiwix/history/{row['id']}/dry-run", headers=HOUSEHOLD)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["origin"] == "dry_run" and body["search_pattern"] == "sourdough"
    assert body["decision"] == "top full-text match" and body["status"] == "done"
    assert [c["path"] for c in body["candidates"]] == ["A/Sourdough_1", "A/Sourdough_2"]
    assert "person_id" not in body
    assert len(await _rows(live_sdk)) == 1          # no new row
    assert shelf.searched[-1] == ("sourdough", ["u1"])
    assert web.post("/api/plugins/kiwix/history/999999/dry-run",
                    headers=HOUSEHOLD).status_code == 404


async def test_dashboard_lookup_is_recorded(live_sdk, shelf, clients) -> None:
    core, _ = clients
    shelf.answers = [[_hit(1)]]
    resp = core.post("/v1/plugins/kiwix/lookup", json={"query": "sourdough"}, headers=HOUSEHOLD)
    assert resp.json()["ok"] is True
    row = await _one(live_sdk)
    assert row["origin"] == "web" and row["status"] == "extract_only"
    assert row["answer"] == row["extract"]


# ─── retention ───────────────────────────────────────────────────────────


async def test_retention_defaults_to_30_days(live_sdk) -> None:
    assert make_settings().lookup_retention_days == 30
    await _seed(live_sdk, [{"q": "old", "age_days": 31}, {"q": "recent", "age_days": 29}])
    await history.KiwixHistoryCleanup(live_sdk).tick()
    assert [r["question"] for r in await _rows(live_sdk)] == ["recent"]
    assert ("lookups_changed", "reaped") in live_sdk.realtime.notified


@pytest.mark.parametrize("house", [None, "forever"])
async def test_retention_zero_keeps_everything(live_sdk, house) -> None:
    """0 keeps every lookup while the house says nothing (a core before
    SDK 1.17) or keeps voice history forever."""
    live_sdk.config = make_settings(zim_dir=live_sdk.config.zim_dir, lookup_retention_days=0)
    live_sdk.core_config = (SimpleNamespace(voice_history_keep=house) if house
                            else SimpleNamespace())
    await _seed(live_sdk, [{"q": "ancient", "age_days": 4000}])
    assert await server.reap_lookups(live_sdk) == 0
    assert len(await _rows(live_sdk)) == 1


async def test_retention_zero_yields_to_the_houses_keep(live_sdk) -> None:
    """M8: never longer than the house keeps what people say (SDK 1.17)."""
    live_sdk.config = make_settings(zim_dir=live_sdk.config.zim_dir, lookup_retention_days=0)
    live_sdk.core_config = SimpleNamespace(voice_history_keep="90")
    await _seed(live_sdk, [{"q": "ancient", "age_days": 4000}, {"q": "recent", "age_days": 1}])
    assert await server.reap_lookups(live_sdk) == 1
    assert [r["question"] for r in await _rows(live_sdk)] == ["recent"]


def test_cleanup_worker_runs_without_the_watchdog() -> None:
    w = history.KiwixHistoryCleanup.__dict__
    assert w["enabled_setting"] is None
    assert w["interval_setting"] == "history_cleanup_interval_sec"
    assert make_settings().history_cleanup_interval_sec > 0
