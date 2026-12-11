"""1.1.2: the library before (and right after) its first book.

* An empty shelf offers no control that can't do what it says: the
  server reports ``no_archives`` only while it would start by itself
  (a deliberately stopped server reads ``stopped`` and offers start);
  the page's refresh converges when a first archive was just dropped in.
* The archive folder's real path reaches the household-tier overview
  (``archive_folder``), so the page can name it.
* ``/starter``: a few small books, the smallest flavour of each, loaded
  without a click; "internet off" and "didn't answer" are told apart.
* A finished download refreshes the server at once.
* The container runs as the files' owner (``--user``), so a 0640
  archive in a 0750 folder (the services' 0027 umask) is served; a
  server that opens none of the folder's archives is an error, not
  "online · 0 archives".
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

from domovoi.sdk.facade import PluginDB

from domovoi_plugin_kiwix import core as core_mod
from domovoi_plugin_kiwix import catalog, downloads, provision, server
from domovoi_plugin_kiwix import web as web_mod
from domovoi_plugin_kiwix.client import CatalogEntry
from domovoi_plugin_kiwix.workers import KiwixDownloader

from tests.conftest import make_settings, requires_db


def _drop_zim(folder: Path, name: str = "first.zim") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(b"ZIM\x04" + b"\0" * 64)
    return path


class _Answers:
    """KiwixClient double for the local server: how many books it serves."""

    books: int | None = None

    def __init__(self, *a: Any, **k: Any) -> None:
        pass

    async def total_books(self):
        return type(self).books

    async def catalog_entries(self, **kwargs):
        return []


@pytest.fixture
def no_docker(monkeypatch):
    """Docker present but empty: nothing is created, removed or run."""
    calls: list[str] = []
    monkeypatch.setattr(provision, "docker_available", lambda: True)

    async def state(name):
        return None

    async def remove(name):
        calls.append("remove")

    monkeypatch.setattr(provision, "container_state", state)
    monkeypatch.setattr(provision, "remove_container", remove)
    return calls


async def _set_row(sdk, **fields) -> None:
    sets = ", ".join(f"{k} = :{k}" for k in fields)
    async with sdk.db.session_scope() as s:
        await s.execute(
            text(f"UPDATE plugin_kiwix.kiwix_server SET {sets} WHERE id = 1"),
            fields,
        )


# ─── status: no_archives only while it starts by itself ──────────────────


@requires_db
async def test_an_empty_folder_waits_and_names_the_folder(live_sdk, no_docker, monkeypatch):
    monkeypatch.setattr(server, "local_client", lambda sdk: _Answers())
    _Answers.books = None
    row = await server.refresh(live_sdk)
    assert row["status"] == "no_archives"
    assert row["archive_folder"] == str(Path(live_sdk.config.zim_dir).expanduser())
    assert ("server_changed", "no_archives") in live_sdk.realtime.notified


@requires_db
async def test_a_stopped_server_with_no_archives_reads_stopped(live_sdk, no_docker, monkeypatch):
    """It will NOT start by itself when a book arrives, so the page must
    offer start (not the "starts by itself" line)."""
    monkeypatch.setattr(server, "local_client", lambda sdk: _Answers())
    _Answers.books = None
    await server.ensure_row(live_sdk)
    await server.set_desired_state(live_sdk, "stopped")
    row = await server.probe_and_update(live_sdk)
    assert row["status"] == "stopped"

    await server.set_desired_state(live_sdk, "running")
    row = await server.probe_and_update(live_sdk)
    assert row["status"] == "no_archives"


@requires_db
async def test_refresh_with_a_first_archive_dropped_in_converges(live_sdk, monkeypatch):
    """The page's refresh (check_now) runs the reconcile when the row
    still waits for a first book and one is now in the folder."""
    calls: list[str] = []

    async def refresh(sdk):
        calls.append("refresh")

    async def probe(sdk):
        calls.append("probe")

    monkeypatch.setattr(server, "refresh", refresh)
    monkeypatch.setattr(server, "probe_and_update", probe)
    await server.ensure_row(live_sdk)
    await _set_row(live_sdk, status="no_archives")

    await server.check_now(live_sdk)
    assert calls == ["probe"]                  # still empty: a plain probe

    _drop_zim(Path(live_sdk.config.zim_dir))
    await server.check_now(live_sdk)
    assert calls == ["probe", "refresh"]       # first book: converge now

    await _set_row(live_sdk, status="online")
    await server.check_now(live_sdk)
    assert calls == ["probe", "refresh", "probe"]


async def test_refreshes_never_overlap(stub_sdk, monkeypatch):
    """Two refreshes at once would both `docker run` the same name."""
    running = 0
    peak = 0

    async def reconcile(sdk):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1

    async def probe(sdk):
        return None

    monkeypatch.setattr(server, "reconcile", reconcile)
    monkeypatch.setattr(server, "probe_and_update", probe)
    await asyncio.gather(*(server.refresh(stub_sdk) for _ in range(3)))
    assert peak == 1


# ─── the 1.1.1 install: online, 0 archives, a finished download ──────────


@requires_db
async def test_a_server_that_opens_none_of_the_archives_is_an_error(live_sdk, monkeypatch):
    monkeypatch.setattr(server, "local_client", lambda sdk: _Answers())
    monkeypatch.setattr(provision, "docker_available", lambda: True)

    async def running(name):
        return ("running", datetime.now(timezone.utc) - timedelta(hours=1))

    monkeypatch.setattr(provision, "container_state", running)
    await server.ensure_row(live_sdk)
    _drop_zim(Path(live_sdk.config.zim_dir), "ifixit_en_all_2025-12.zim")

    _Answers.books = 0
    row = await server.probe_and_update(live_sdk)
    assert row["status"] == "error"
    assert "opened none of the 1 archive in" in row["last_error"]

    _Answers.books = 1                          # served after the fix
    row = await server.probe_and_update(live_sdk)
    assert row["status"] == "online" and row["last_error"] is None


def test_the_container_runs_as_the_files_owner(tmp_path, monkeypatch):
    monkeypatch.setattr(provision, "container_user", lambda: "1000:1000")
    zims = tmp_path / "zims"
    _drop_zim(zims)
    seen: list[tuple] = []

    async def run(*args, timeout=60.0):
        seen.append(args)
        return 0, "", ""

    monkeypatch.setattr(provision, "_run_docker", run)
    asyncio.run(provision.create_container(
        name="domovoi-kiwix", image="i", http_port=9467, zim_dir=str(zims),
    ))
    args = seen[0]
    assert args[args.index("--user") + 1] == "1000:1000"
    # Before the image: a docker option, not a kiwix-serve argument.
    assert args.index("--user") < args.index("i")


def test_without_uids_no_user_is_passed(tmp_path, monkeypatch):
    monkeypatch.setattr(provision, "container_user", lambda: None)
    zims = tmp_path / "zims"
    _drop_zim(zims)
    seen: list[tuple] = []

    async def run(*args, timeout=60.0):
        seen.append(args)
        return 0, "", ""

    monkeypatch.setattr(provision, "_run_docker", run)
    asyncio.run(provision.create_container(
        name="domovoi-kiwix", image="i", http_port=9467, zim_dir=str(zims),
    ))
    assert "--user" not in seen[0]


def test_the_user_is_in_the_signature_so_old_containers_are_recreated(tmp_path, monkeypatch):
    zims = str(tmp_path / "zims")
    monkeypatch.setattr(provision, "container_user", lambda: None)
    before = provision.signature(image="i", http_port=9467, zim_dir=zims)
    monkeypatch.setattr(provision, "container_user", lambda: "1000:1000")
    after = provision.signature(image="i", http_port=9467, zim_dir=zims)
    assert before != after and after.endswith("user=1000:1000")


def test_container_user_is_this_process(monkeypatch):
    monkeypatch.setattr(provision.os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(provision.os, "getgid", lambda: 1001, raising=False)
    assert provision.container_user() == "1000:1001"
    monkeypatch.delattr(provision.os, "getuid")
    assert provision.container_user() is None


# ─── a finished download refreshes at once ───────────────────────────────


@pytest.mark.parametrize("ends, refreshed", [("done", 1), ("failed", 0)])
async def test_a_finished_download_refreshes_the_server(stub_sdk, monkeypatch, ends, refreshed):
    calls: list[str] = []

    jobs = [{"id": 7}]

    async def claim(sdk):
        return jobs.pop() if jobs else None     # one job, then an empty queue

    async def run_one(sdk, job):
        calls.append("run")

    async def status_of(sdk, download_id):
        return ends

    async def refresh(sdk):
        calls.append("refresh")

    monkeypatch.setattr(downloads, "claim_next", claim)
    monkeypatch.setattr(downloads, "run_one", run_one)
    monkeypatch.setattr(downloads, "_status_of", status_of)
    monkeypatch.setattr(server, "refresh", refresh)
    await KiwixDownloader(stub_sdk).tick()
    assert calls.count("refresh") == refreshed


# ─── /starter ────────────────────────────────────────────────────────────


def _entry(name, size, flavour):
    return CatalogEntry(
        uuid=f"{name}-{flavour}", name=name, title=name, description="",
        language="eng", category="", size_bytes=size,
        download_url=f"https://lb.download.kiwix.org/zim/{name}_{flavour}.zim.meta4",
    )


class _Library:
    """The remote library: name= answers every flavour of that name."""

    down = False
    asked: list = []

    def __init__(self, *a: Any, **k: Any) -> None:
        pass

    async def catalog_entries(self, **kwargs):
        type(self).asked.append(kwargs)
        if type(self).down:
            return None
        name = kwargs.get("name")
        if name == "wikipedia_en_top":
            return [_entry(name, 6_000, "maxi"), _entry(name, 280, "mini"),
                    _entry(name, 2_600, "nopic")]
        if name == "devdocs_en_python":
            return [_entry(name, 4, "")]
        return []                               # not in this library


@pytest.fixture
def core_client(stub_sdk, monkeypatch):
    monkeypatch.setattr(catalog, "KiwixClient", _Library)
    _Library.down = False
    _Library.asked = []
    app = FastAPI()
    app.include_router(core_mod._build_core_router(stub_sdk), prefix="/v1/plugins/kiwix")
    return stub_sdk, TestClient(app)


def test_starter_offers_the_smallest_flavour_of_each_book(core_client):
    _, client = core_client
    body = client.get("/v1/plugins/kiwix/starter").json()
    assert body["unavailable"] is None
    assert [(e["name"], e["size_bytes"]) for e in body["entries"]] == [
        ("wikipedia_en_top", 280), ("devdocs_en_python", 4),
    ]
    assert body["entries"][0]["download_url"].endswith("_mini.zim.meta4")
    assert {a["name"] for a in _Library.asked} == set(core_mod.STARTER_BOOKS)


def test_starter_says_when_the_library_did_not_answer(core_client):
    _, client = core_client
    _Library.down = True
    body = client.get("/v1/plugins/kiwix/starter").json()
    assert body == {"entries": [], "unavailable": "unreachable"}


def test_starter_and_browse_say_when_internet_access_is_off(core_client):
    sdk, client = core_client
    sdk.connectivity = SimpleNamespace(online=False, reason="turned_off")
    body = client.get("/v1/plugins/kiwix/starter").json()
    assert body == {"entries": [], "unavailable": "internet_off"}
    assert _Library.asked == []                 # nothing tried

    resp = client.get("/v1/plugins/kiwix/remote-catalog?q=wiki")
    assert resp.status_code == 200          # an empty page that says why (1.2.0)
    assert resp.json()["items"] == []
    assert resp.json()["unavailable"] == "internet_off"


def test_an_older_core_without_an_internet_answer_just_tries(core_client):
    sdk, client = core_client
    sdk.connectivity = SimpleNamespace(online=True)      # SDK < 1.4: no reason
    assert client.get("/v1/plugins/kiwix/starter").json()["entries"]


# ─── the dashboard hop ───────────────────────────────────────────────────


class _Core:
    def __init__(self) -> None:
        self.fail = False
        self.gets: list[str] = []

    async def get(self, path, *, params=None):
        if self.fail:
            raise RuntimeError("core service unreachable")
        self.gets.append(path)
        if path.endswith("/starter"):
            return {"entries": [{"name": "x"}], "unavailable": None}
        return {"docker_available": True}


class _Ctx:
    def __init__(self) -> None:
        self.slug = "kiwix"
        self.db_session_scope = PluginDB("kiwix").session_scope
        self.core = _Core()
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


def test_the_dashboard_proxies_starter_and_survives_the_core_down(web_client):
    ctx, client = web_client
    assert client.get("/api/plugins/kiwix/starter").json()["entries"] == [{"name": "x"}]
    assert ctx.core.gets == ["/v1/plugins/kiwix/starter"]
    ctx.core.fail = True
    assert client.get("/api/plugins/kiwix/starter").json() == {
        "entries": [], "unavailable": "core_offline",
    }


async def _seed_folder(folder: str | None) -> None:
    async with PluginDB("kiwix").session_scope() as s:
        for table in ("kiwix_server", "kiwix_zims", "kiwix_lookups", "kiwix_downloads"):
            await s.execute(text(f"TRUNCATE {table}"))
        await s.execute(
            text("INSERT INTO kiwix_server (id, status, archive_folder) "
                 "VALUES (1, 'no_archives', :f)"),
            {"f": folder},
        )


@requires_db
def test_the_overview_names_the_folder_but_the_snapshot_does_not(web_client):
    ctx, client = web_client
    asyncio.run(_seed_folder("/home/alex/Kiwix/zims"))
    body = client.get("/api/plugins/kiwix/overview").json()
    assert body["archive_folder"] == "/home/alex/Kiwix/zims"
    assert body["server"]["status"] == "no_archives"
    assert "archive_folder" not in body["server"]

    async def snap():
        async with PluginDB("kiwix").session_scope() as s:
            return await web_mod.snapshot_server(s)

    assert "archive_folder" not in asyncio.run(snap())["server"]
