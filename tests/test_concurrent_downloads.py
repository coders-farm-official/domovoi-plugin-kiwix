"""1.2.3: downloads side by side.

* "Downloads at once" (1-3, default 2) archives run together; the cap
  holds.
* The smallest pending book starts first (unknown sizes last, then first
  come first served), so a small book never waits behind a huge one.
* A row starts only when the disk holds what the running downloads still
  have to write plus this one; otherwise it fails saying so.
* A claim is this process's (run id + heartbeat): a live claim is never
  taken twice; a stale one (the process is gone) goes back to the queue
  and resumes from its .part; a stopping worker hands its rows back.
* Cancel works per download while another runs.
"""

from __future__ import annotations

import asyncio
from collections import namedtuple
from typing import Any

import pytest
from sqlalchemy import text

from domovoi_plugin_kiwix import downloads, provision, server
from domovoi_plugin_kiwix.workers import KiwixDownloader

from tests.conftest import make_settings, requires_db

pytestmark = requires_db

ZIM = b"ZIM\x04"
LIB = "https://library.kiwix.org/zim/"
Usage = namedtuple("Usage", "total used free")


def _body(n: int) -> bytes:
    return ZIM + b"x" * (n - len(ZIM))


class _Gate:
    """A response that streams its body only once the test opens it."""

    def __init__(self, body: bytes, gate: asyncio.Event, headers=None):
        self.status_code = 200
        self._body = body
        self._gate = gate
        self.headers = headers or {"content-length": str(len(body))}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_bytes(self, chunk):
        yield self._body[:len(ZIM)]          # the first bytes come at once
        await self._gate.wait()
        rest = self._body[len(ZIM):]
        for i in range(0, len(rest), chunk):
            yield rest[i:i + chunk]


class _Mirror:
    """Serves every archive URL; each body waits on its own gate."""

    def __init__(self, bodies: dict[str, bytes]):
        self.bodies = bodies
        self.gates = {u: asyncio.Event() for u in bodies}
        self.requests: list[dict[str, Any]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def stream(self, method, url, headers=None, follow_redirects=True):
        if url.endswith(".sha256"):
            # Since 1.4.3 a direct link needs the library's checksum file.
            import hashlib

            archive = url[: -len(".sha256")]
            line = f"{hashlib.sha256(self.bodies[archive]).hexdigest()}  {archive.rsplit('/', 1)[1]}"
            gate = asyncio.Event()
            gate.set()
            return _Gate(line.encode(), gate)
        self.requests.append({"url": url, "headers": dict(headers or {})})
        body = self.bodies[url]
        start = 0
        rng = (headers or {}).get("Range")
        if rng:
            start = int(rng.split("=")[1].rstrip("-"))
        resp = _Gate(body[start:] if start else body, self.gates[url],
                     headers={"content-length": str(len(body) - start)})
        if start:
            resp.status_code = 206
        return resp


def _wire(sdk, bodies: dict[str, bytes]) -> _Mirror:
    mirror = _Mirror(bodies)
    sdk.http = type("H", (), {"client": staticmethod(lambda **kw: mirror)})()
    return mirror


async def _queue(sdk, name: str, size: int) -> int:
    q = await downloads.enqueue(sdk, url=f"{LIB}{name}.zim", book_name=name,
                                title=name, size_bytes=size)
    assert q["ok"], q
    return q["id"]


async def _rows(sdk) -> dict[int, dict]:
    async with sdk.db.session_scope() as s:
        rows = (await s.execute(text(
            "SELECT id, book_name, status, error, claimed_by, total_bytes "
            "FROM plugin_kiwix.kiwix_downloads ORDER BY id"))).mappings().all()
    return {r["id"]: dict(r) for r in rows}


async def _until(pred, timeout=5.0):
    end = asyncio.get_running_loop().time() + timeout
    while not await pred():
        assert asyncio.get_running_loop().time() < end, "timed out"
        await asyncio.sleep(0.02)


@pytest.fixture
def worker(live_sdk, monkeypatch):
    async def no_refresh(sdk):
        return None

    monkeypatch.setattr(server, "refresh", no_refresh)
    live_sdk.config = make_settings(zim_dir=live_sdk.config.zim_dir,
                                    downloader_interval_sec=0.05)
    return KiwixDownloader(live_sdk)


def _set(sdk, **kw):
    sdk.config = make_settings(zim_dir=sdk.config.zim_dir, downloader_interval_sec=0.05, **kw)


# ─── two at once, and the cap ────────────────────────────────────────────


async def test_two_run_at_once_and_the_third_waits(live_sdk, worker):
    ids = [await _queue(live_sdk, f"book{i}", 4000 + i) for i in range(3)]
    mirror = _wire(live_sdk, {f"{LIB}book{i}.zim": _body(4000 + i) for i in range(3)})
    tick = asyncio.create_task(worker.tick())

    async def two_active():
        return [r["status"] for r in (await _rows(live_sdk)).values()].count("active") == 2

    await _until(two_active)
    rows = await _rows(live_sdk)
    assert [rows[i]["status"] for i in ids] == ["active", "active", "pending"]
    assert {rows[i]["claimed_by"] for i in ids[:2]} == {downloads.RUN_ID}

    for gate in mirror.gates.values():
        gate.set()
    await asyncio.wait_for(tick, 5)
    assert [r["status"] for r in (await _rows(live_sdk)).values()] == ["done"] * 3
    root = provision.ensure_zim_dir(live_sdk.config.zim_dir)
    assert sorted(n for n, _ in provision.zim_set(str(root))) == ["book0.zim", "book1.zim", "book2.zim"]


@pytest.mark.parametrize("setting, cap", [(1, 1), (3, 3), (9, 3), (0, 1)])
async def test_the_cap(live_sdk, worker, setting, cap):
    _set(live_sdk, downloads_at_once=setting)
    assert downloads.slots(live_sdk) == cap
    for i in range(4):
        await _queue(live_sdk, f"cap{i}", 3000 + i)
    mirror = _wire(live_sdk, {f"{LIB}cap{i}.zim": _body(3000 + i) for i in range(4)})
    tick = asyncio.create_task(worker.tick())

    async def started():
        return [r["status"] for r in (await _rows(live_sdk)).values()].count("active") == cap

    await _until(started)
    await asyncio.sleep(0.2)                  # several ticks' worth: still the cap
    assert [r["status"] for r in (await _rows(live_sdk)).values()].count("active") == cap
    for gate in mirror.gates.values():
        gate.set()
    await asyncio.wait_for(tick, 5)


# ─── smallest first ──────────────────────────────────────────────────────


async def test_the_smallest_pending_book_starts_first(live_sdk):
    huge = await _queue(live_sdk, "huge", 50 * 2**20)
    unknown = await _queue(live_sdk, "unknown", 0)
    small_a = await _queue(live_sdk, "small_a", 10 * 2**20)
    small_b = await _queue(live_sdk, "small_b", 10 * 2**20)
    order = []
    while (job := await downloads.claim_next(live_sdk)) is not None:
        order.append(job["id"])
    assert order == [small_a, small_b, huge, unknown]


# ─── the disk reservation ────────────────────────────────────────────────


async def test_a_book_that_does_not_fit_beside_the_running_ones_is_refused(live_sdk, monkeypatch):
    running = await _queue(live_sdk, "running", 6 * 2**30)
    waiting = await _queue(live_sdk, "waiting", 7 * 2**30)
    assert (await downloads.claim_next(live_sdk))["id"] == running
    # 10 GiB free: the running one still has 6 GiB to write, this one 7.
    monkeypatch.setattr(downloads.shutil, "disk_usage",
                        lambda p: Usage(100 * 2**30, 90 * 2**30, 10 * 2**30))
    assert await downloads.claim_next(live_sdk) is None
    row = (await _rows(live_sdk))[waiting]
    assert row["status"] == "failed"
    assert "not enough disk to start this" in row["error"]
    assert "the downloads running now" in row["error"] and "retry" in row["error"]


async def test_a_book_that_fits_starts(live_sdk, monkeypatch):
    await _queue(live_sdk, "running", 2 * 2**30)
    second = await _queue(live_sdk, "second", 3 * 2**30)
    await downloads.claim_next(live_sdk)
    monkeypatch.setattr(downloads.shutil, "disk_usage",
                        lambda p: Usage(100 * 2**30, 90 * 2**30, 10 * 2**30))
    assert (await downloads.claim_next(live_sdk))["id"] == second


# ─── claims across a restart ─────────────────────────────────────────────


async def test_a_live_claim_is_never_taken_twice(live_sdk):
    rid = await _queue(live_sdk, "busy", 4000)
    async with live_sdk.db.session_scope() as s:
        await s.execute(text(
            "UPDATE plugin_kiwix.kiwix_downloads SET status = 'active', "
            "claimed_by = 'another-process', heartbeat_at = NOW() WHERE id = :i"), {"i": rid})
    assert await downloads.claim_next(live_sdk) is None
    assert (await _rows(live_sdk))[rid]["claimed_by"] == "another-process"


async def test_a_restart_mid_download_resumes_once(live_sdk, worker):
    """The old process wrote half the archive, then died: its claim goes
    stale, the row goes back to the queue, and this process resumes it
    from the .part with a Range request, exactly once."""
    body = _body(8000)
    rid = await _queue(live_sdk, "resume", len(body))
    root = provision.ensure_zim_dir(live_sdk.config.zim_dir)
    part = root / provision.INCOMING_DIRNAME / "resume.zim.part"
    part.write_bytes(body[:3000])
    async with live_sdk.db.session_scope() as s:
        await s.execute(text(
            "UPDATE plugin_kiwix.kiwix_downloads SET status = 'active', downloaded_bytes = 3000, "
            "claimed_by = 'old-process', "
            "heartbeat_at = NOW() - interval '1 hour' WHERE id = :i"), {"i": rid})

    mirror = _wire(live_sdk, {f"{LIB}resume.zim": body})
    for gate in mirror.gates.values():
        gate.set()
    await asyncio.wait_for(worker.tick(), 5)

    row = (await _rows(live_sdk))[rid]
    assert row["status"] == "done" and row["claimed_by"] == downloads.RUN_ID
    assert len(mirror.requests) == 1                          # one claim, one transfer
    assert mirror.requests[0]["headers"]["Range"] == "bytes=3000-"
    assert (root / "resume.zim").read_bytes() == body


async def test_a_stopping_worker_hands_its_rows_back(live_sdk, worker):
    ids = [await _queue(live_sdk, f"stop{i}", 5000) for i in range(2)]
    _wire(live_sdk, {f"{LIB}stop{i}.zim": _body(5000) for i in range(2)})
    tick = asyncio.create_task(worker.tick())

    async def both():
        return all(r["status"] == "active" for r in (await _rows(live_sdk)).values())

    await _until(both)
    tick.cancel()                                 # the runner stopping the worker
    with pytest.raises(asyncio.CancelledError):
        await tick
    rows = await _rows(live_sdk)
    assert [rows[i]["status"] for i in ids] == ["pending", "pending"]
    assert all(rows[i]["claimed_by"] is None for i in ids)


async def test_a_download_that_lost_its_row_stops_and_keeps_the_part(live_sdk):
    body = _body(2 * 2**20)
    rid = await _queue(live_sdk, "lost", len(body))
    mirror = _wire(live_sdk, {f"{LIB}lost.zim": body})
    job = await downloads.claim_next(live_sdk)
    async with live_sdk.db.session_scope() as s:       # another process took it over
        await s.execute(text(
            "UPDATE plugin_kiwix.kiwix_downloads SET claimed_by = 'other' WHERE id = :i"),
            {"i": rid})
    mirror.gates[f"{LIB}lost.zim"].set()
    await downloads.run_one(live_sdk, job)
    root = provision.ensure_zim_dir(live_sdk.config.zim_dir)
    assert not (root / "lost.zim").exists()
    assert (root / provision.INCOMING_DIRNAME / "lost.zim.part").exists()
    assert (await _rows(live_sdk))[rid]["status"] == "active"   # untouched, the other's


async def test_heartbeat_touches_only_this_processs_claims(live_sdk):
    mine = await _queue(live_sdk, "mine", 4000)
    theirs = await _queue(live_sdk, "theirs", 5000)
    await downloads.claim_next(live_sdk)
    async with live_sdk.db.session_scope() as s:
        await s.execute(text(
            "UPDATE plugin_kiwix.kiwix_downloads SET status = 'active', claimed_by = 'x', "
            "heartbeat_at = NOW() - interval '1 hour' WHERE id = :t"), {"t": theirs})
        await s.execute(text(
            "UPDATE plugin_kiwix.kiwix_downloads SET heartbeat_at = NOW() - interval '1 hour' "
            "WHERE id = :m"), {"m": mine})
    await downloads.heartbeat(live_sdk, [mine, theirs])
    async with live_sdk.db.session_scope() as s:
        fresh = dict((await s.execute(text(
            "SELECT id, heartbeat_at > NOW() - interval '1 minute' "
            "FROM plugin_kiwix.kiwix_downloads"))).all())
    assert fresh == {mine: True, theirs: False}


# ─── cancel one while another runs ───────────────────────────────────────


async def test_cancel_one_while_the_other_finishes(live_sdk, worker):
    a = await _queue(live_sdk, "keep", 2 * 2**20)
    b = await _queue(live_sdk, "drop", 2 * 2**20 + 1)
    mirror = _wire(live_sdk, {f"{LIB}keep.zim": _body(2 * 2**20),
                              f"{LIB}drop.zim": _body(2 * 2**20 + 1)})
    tick = asyncio.create_task(worker.tick())

    async def both():
        return all(r["status"] == "active" for r in (await _rows(live_sdk)).values())

    await _until(both)
    assert await downloads.cancel(live_sdk, b)
    for gate in mirror.gates.values():
        gate.set()
    await asyncio.wait_for(tick, 5)
    rows = await _rows(live_sdk)
    assert rows[a]["status"] == "done" and rows[b]["status"] == "cancelled"
    root = provision.ensure_zim_dir(live_sdk.config.zim_dir)
    assert (root / "keep.zim").exists() and not (root / "drop.zim").exists()
    assert not (root / provision.INCOMING_DIRNAME / "drop.zim.part").exists()
