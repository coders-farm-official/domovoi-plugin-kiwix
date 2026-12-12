"""A7-02 — the Library overview carries the household's lookups, so it
is a household read.

``GET /api/plugins/kiwix/overview`` returns the newest lookups — the
room each one came from, the question, the article extract and the
spoken summary. Plugin GETs are open unless marked, and this one was
not, so any LAN caller with no credential could poll what each room
asked the encyclopedia. It is now ``@device_endpoint``: the web gate
runs ``require_device_read`` (household token in the header or the
query, admin Bearer, or the admin dashboard cookie), and no credential
is a 401 before a row is read.

DB-free: the router is mounted behind the real gate
(``domovoi.webkit.enforce_route_tier``) with ``domovoi.admin_auth``'s
database primitives replaced by an in-memory household, and the plugin
reads replaced by one fixed lookup.
"""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from domovoi import admin_auth, webkit

from domovoi_plugin_kiwix import web as web_mod

TOKEN = "household-token-for-the-tier-tests"
LOOKUP = {
    "id": 1, "room_id": "bedroom", "origin": "voice",
    "question": "what is a migraine", "article_title": "Migraine",
    "book_name": "wikimed", "article_path": "A/Migraine",
    "extract": "A migraine is ...", "summary": "...", "status": "done",
}


@pytest.fixture
def household(monkeypatch):
    """Admin set up (so no pre-setup grace), one valid household token."""
    admin_auth.DEVICE_TOKEN_BACKOFF.reset()

    @asynccontextmanager
    async def scope():
        yield object()

    async def has_admin_auth(_s):
        return True

    async def validate_token(_s, token):
        return False

    async def validate_device_token(_s, candidate):
        return candidate == TOKEN

    monkeypatch.setattr(admin_auth, "session_scope", scope)
    monkeypatch.setattr(admin_auth, "has_admin_auth", has_admin_auth)
    monkeypatch.setattr(admin_auth, "validate_token", validate_token)
    monkeypatch.setattr(admin_auth, "validate_device_token", validate_device_token)
    yield
    admin_auth.DEVICE_TOKEN_BACKOFF.reset()


@pytest.fixture
def reads(monkeypatch):
    """The overview's five reads, counted, with one lookup on file."""
    count = {"reads": 0}

    async def server(_s, **_k):
        count["reads"] += 1
        return {"status": "online"}

    async def nothing(_s):
        count["reads"] += 1
        return []

    async def lookups(_s):
        count["reads"] += 1
        return [dict(LOOKUP)]

    async def folder(_s):
        count["reads"] += 1
        return "/home/alex/Kiwix/zims"

    monkeypatch.setattr(web_mod, "_read_server", server)
    monkeypatch.setattr(web_mod, "_read_zims", nothing)
    monkeypatch.setattr(web_mod, "_read_downloads", nothing)
    monkeypatch.setattr(web_mod, "_read_lookups", lookups)
    monkeypatch.setattr(web_mod, "_read_archive_folder", folder)
    return count


class _Core:
    async def get(self, path, *, params=None):
        return {"docker_available": True}


class _Ctx:
    def __init__(self) -> None:
        self.slug = "kiwix"
        self.core = _Core()
        self.routers: list = []

    @asynccontextmanager
    async def db_session_scope(self):
        yield object()

    def add_router(self, router) -> None:
        self.routers.append(router)


@pytest.fixture
def client() -> TestClient:
    ctx = _Ctx()
    web_mod.register_web(ctx)
    app = FastAPI()
    app.include_router(
        ctx.routers[0], prefix="/api/plugins/kiwix",
        dependencies=[Depends(webkit.enforce_route_tier)],
    )
    return TestClient(app, raise_server_exceptions=False)


def test_the_overview_is_a_household_read() -> None:
    ctx = _Ctx()
    web_mod.register_web(ctx)
    tiers = {
        route.path: webkit.endpoint_tier(route.endpoint)
        for route in ctx.routers[0].routes
        if "GET" in (getattr(route, "methods", None) or ())
    }
    assert tiers["/overview"] == "device"
    # The count and the public catalog listing carry no household speech:
    # unmarked, and an unmarked GET passes the gate with no credential.
    assert tiers["/badge"] != "device"
    assert tiers["/remote-catalog"] != "device"


def test_an_anonymous_caller_gets_no_lookups(household, reads, client) -> None:
    resp = client.get("/api/plugins/kiwix/overview")
    assert resp.status_code == 401, resp.text
    assert "bedroom" not in resp.text and "migraine" not in resp.text
    assert reads["reads"] == 0, "nothing was read for an anonymous caller"


def test_a_wrong_token_gets_no_lookups(household, reads, client) -> None:
    resp = client.get(
        "/api/plugins/kiwix/overview",
        headers={admin_auth.DEVICE_TOKEN_HEADER: "not-the-household-token"},
    )
    assert resp.status_code == 401, resp.text
    assert reads["reads"] == 0


@pytest.mark.parametrize("where", ["header", "query"])
def test_a_paired_device_reads_the_overview(household, reads, client, where) -> None:
    if where == "header":
        resp = client.get(
            "/api/plugins/kiwix/overview",
            headers={admin_auth.DEVICE_TOKEN_HEADER: TOKEN},
        )
    else:
        resp = client.get(
            "/api/plugins/kiwix/overview", params={"device_token": TOKEN}
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["lookups"] == [LOOKUP]
    assert body["core_online"] is True


def test_the_badge_stays_open(household, client, monkeypatch) -> None:
    class _Result:
        def first(self):
            return (2,)

    class _Session:
        async def execute(self, *_a, **_k):
            return _Result()

    ctx = _Ctx()

    @asynccontextmanager
    async def scope():
        yield _Session()

    ctx.db_session_scope = scope
    web_mod.register_web(ctx)
    app = FastAPI()
    app.include_router(
        ctx.routers[0], prefix="/api/plugins/kiwix",
        dependencies=[Depends(webkit.enforce_route_tier)],
    )
    resp = TestClient(app).get("/api/plugins/kiwix/badge")
    assert resp.status_code == 200
    assert resp.json() == {"active_downloads": 2}
