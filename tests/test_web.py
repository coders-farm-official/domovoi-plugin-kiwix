"""Web-entry tests: import hygiene, overview read surface, proxy wiring
with admin forwarding, badge, and snapshot contracts."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from domovoi.plugins_runtime.manifest import (
    check_web_import_hygiene,
    parse_manifest_dir,
)
from domovoi.sdk.facade import PluginDB

from domovoi_plugin_kiwix import web as web_mod

from tests.conftest import requires_db

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def test_web_import_hygiene_clean() -> None:
    manifest = parse_manifest_dir(PLUGIN_ROOT)
    assert check_web_import_hygiene(PLUGIN_ROOT, manifest) == []


def test_snapshots_dict_matches_manifest() -> None:
    manifest = parse_manifest_dir(PLUGIN_ROOT)
    declared = {r.snapshot for r in manifest.realtime if r.snapshot}
    assert declared <= set(web_mod.SNAPSHOTS)


class _RecordingCore:
    def __init__(self) -> None:
        self.fail = False
        self.gets: list[str] = []
        self.get_params: list = []
        self.posts: list[tuple[str, bool]] = []

    async def get(self, path: str, *, params=None):
        if self.fail:
            raise RuntimeError("core service unreachable")
        self.gets.append(path)
        self.get_params.append(params)
        if "remote-catalog" in path:
            return {"entries": [{"name": "x"}]}
        return {"docker_available": True}

    async def post(self, path: str, *, json=None):
        self.posts.append((path, False))
        return {"ok": True}

    async def post_admin(self, path: str, *, json=None, request=None):
        self.posts.append((path, request is not None))
        return {"ok": True}


class _Ctx:
    def __init__(self) -> None:
        self.slug = "kiwix"
        self.db_session_scope = PluginDB("kiwix").session_scope
        self.core = _RecordingCore()
        self.routers: list = []

    def add_router(self, router) -> None:
        self.routers.append(router)


@pytest.fixture
def web_client():
    ctx = _Ctx()
    web_mod.register_web(ctx)
    app = FastAPI()
    app.include_router(ctx.routers[0], prefix="/api/plugins/kiwix")
    return ctx, TestClient(app)


async def _seed() -> None:
    async with PluginDB("kiwix").session_scope() as s:
        for table in ("kiwix_server", "kiwix_zims", "kiwix_lookups",
                      "kiwix_downloads"):
            await s.execute(text(f"TRUNCATE {table}"))
        await s.execute(
            text(
                "INSERT INTO kiwix_server (id, status, book_count, http_port) "
                "VALUES (1, 'online', 2, 9467)"
            )
        )
        await s.execute(
            text(
                "INSERT INTO kiwix_zims (name, title, language, has_fts, size_bytes) "
                "VALUES ('wikipedia_en_simple', 'Wiki', 'eng', TRUE, 100)"
            )
        )
        await s.execute(
            text(
                "INSERT INTO kiwix_lookups (question, status, origin) "
                "VALUES ('sourdough', 'done', 'voice')"
            )
        )
        await s.execute(
            text(
                "INSERT INTO kiwix_downloads "
                "(url, book_name, dest_filename, status) "
                "VALUES ('https://x/y.zim', 'y', 'y.zim', 'active')"
            )
        )


@requires_db
def test_overview_and_badge(web_client) -> None:
    import asyncio
    asyncio.run(_seed())
    ctx, client = web_client

    body = client.get("/api/plugins/kiwix/overview").json()
    assert body["core_online"] is True
    assert body["server"]["status"] == "online"
    assert body["zims"][0]["name"] == "wikipedia_en_simple"
    assert body["lookups"][0]["question"] == "sourdough"
    assert body["downloads"][0]["book_name"] == "y"
    assert "last_checked_at" not in body["server"]     # churn stays home

    badge = client.get("/api/plugins/kiwix/badge").json()
    assert badge["active_downloads"] == 1


@requires_db
def test_overview_degrades_when_core_down(web_client) -> None:
    import asyncio
    asyncio.run(_seed())
    ctx, client = web_client
    ctx.core.fail = True
    body = client.get("/api/plugins/kiwix/overview").json()
    assert body["core_online"] is False
    assert body["server"]["status"] == "online"


def test_proxies_and_admin_forwarding(web_client) -> None:
    ctx, client = web_client
    client.post("/api/plugins/kiwix/lookup", json={"query": "x"})
    client.post("/api/plugins/kiwix/server/start")
    client.post("/api/plugins/kiwix/downloads",
                json={"url": "https://x/y.zim", "book_name": "y"})
    client.post("/api/plugins/kiwix/downloads/3/cancel")
    client.post("/api/plugins/kiwix/downloads/4/retry")
    client.post("/api/plugins/kiwix/probe")
    assert ctx.core.posts == [
        ("lookup", True),                  # device tier: credential forwarded
        ("server/start", True),            # admin-forwarded
        ("downloads", True),
        ("downloads/3/cancel", True),
        ("downloads/4/retry", True),       # admin-forwarded
        ("probe", True),                   # device tier: credential forwarded
    ]
    resp = client.get("/api/plugins/kiwix/remote-catalog?q=wiki&limit=5")
    assert resp.json()["entries"] == [{"name": "x"}]


def test_remote_catalog_hands_the_query_over_as_parameters(web_client) -> None:
    """SIB-8: q and lang travel as request parameters, so a search term
    is encoded once and cannot grow the query string it rides in."""
    ctx, client = web_client
    client.get(
        "/api/plugins/kiwix/remote-catalog",
        params={"q": "wiki & more?count=999", "lang": "eng", "limit": 5,
                "category": "wikipedia", "size": "small", "cursor": "30"},
    )
    assert ctx.core.gets[-1] == "/v1/plugins/kiwix/remote-catalog"
    assert ctx.core.get_params[-1] == {
        "limit": 5, "q": "wiki & more?count=999", "lang": "eng",
        "category": "wikipedia", "size": "small", "cursor": "30",
    }
