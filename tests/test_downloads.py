"""Download queue tests (requires_db): disk guard, dedup, cancel, and
the streaming worker against a fake HTTP stream (resume, restart-on-
ignored-Range, failure-lands-on-row, and the archive checks of SIB-3 /
F-P008: a body that is not a ZIM, a metalink link, the size ceiling).

The URL used throughout is on the configured library's own origin, so
these tests never reach the network; the refusal tier lives DB-free in
test_download_guards.py."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text

from domovoi_plugin_kiwix import downloads, provision

from tests.conftest import requires_db

pytestmark = requires_db

_URL = "https://library.kiwix.org/zim/wikipedia_en_simple.zim"
_ZIM = b"ZIM\x04"


async def _row(sdk, download_id):
    async with sdk.db.session_scope() as s:
        row = (
            await s.execute(
                text("SELECT * FROM kiwix_downloads WHERE id = :id"),
                {"id": download_id},
            )
        ).mappings().first()
        return dict(row)


async def test_enqueue_disk_guard(live_sdk):
    result = await downloads.enqueue(
        live_sdk, url=_URL, book_name="huge", title="Huge",
        size_bytes=10**18,                       # an exabyte — always refused
    )
    assert result["ok"] is False and "disk" in result["error"]


async def test_enqueue_dedup_and_requeue_after_failure(live_sdk):
    first = await downloads.enqueue(
        live_sdk, url=_URL, book_name="wikipedia_en_simple",
        title="Wiki", size_bytes=1000,
    )
    assert first["ok"]
    dup = await downloads.enqueue(
        live_sdk, url=_URL, book_name="wikipedia_en_simple",
        title="Wiki", size_bytes=1000,
    )
    assert dup["ok"] is False and "already queued" in dup["error"]

    async with live_sdk.db.session_scope() as s:
        await s.execute(
            text("UPDATE kiwix_downloads SET status = 'failed' WHERE id = :id"),
            {"id": first["id"]},
        )
    again = await downloads.enqueue(
        live_sdk, url=_URL, book_name="wikipedia_en_simple",
        title="Wiki", size_bytes=1000,
    )
    assert again["ok"]                            # failed rows are re-queueable


async def test_cancel_pending(live_sdk):
    q = await downloads.enqueue(
        live_sdk, url=_URL, book_name="b", title="B", size_bytes=10,
    )
    assert await downloads.cancel(live_sdk, q["id"]) is True
    assert (await _row(live_sdk, q["id"]))["status"] == "cancelled"
    assert await downloads.cancel(live_sdk, q["id"]) is False


# ─── the streaming worker ────────────────────────────────────────────────

class _FakeStreamResponse:
    def __init__(self, status_code: int, body: bytes, headers=None):
        self.status_code = status_code
        self._body = body
        self.headers = headers or {"content-length": str(len(body))}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def aiter_bytes(self, chunk):
        for i in range(0, len(self._body), chunk):
            yield self._body[i: i + chunk]


class _FakePlainResponse:
    def __init__(self, status_code: int, body: bytes, headers=None):
        self.status_code = status_code
        self.content = body
        self.headers = headers or {}


class _FakeStreamClient:
    def __init__(self, responder):
        self._responder = responder
        self.requests: list[dict[str, Any]] = []
        self.metalink = b""
        self.final: bytes | None = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def stream(self, method, url, headers=None, follow_redirects=True):
        self.requests.append({"url": url, "headers": dict(headers or {})})
        # Since 1.4.3 the description and checksum file are streamed too
        # (read up to their caps, redirects checked).
        if url.endswith((".meta4", ".metalink")):
            return _FakeStreamResponse(200, self.metalink,
                                       {"content-type": "application/metalink4+xml"})
        if url.endswith(".sha256"):
            # A direct link needs the checksum file beside it (1.4.3): the
            # hash of what the finished file should be (``final``).
            if self.final is None:
                return _FakeStreamResponse(404, b"")
            digest = hashlib.sha256(self.final).hexdigest()
            return _FakeStreamResponse(200, f"{digest}  {url.rsplit('/', 1)[1][:-7]}".encode())
        return self._responder(headers or {})

    async def get(self, url, headers=None, params=None, follow_redirects=True):
        """Only the metalink description was fetched this way (before 1.4.3)."""
        self.requests.append({"url": url, "headers": dict(headers or {})})
        return _FakePlainResponse(
            200, self.metalink,
            {"content-type": "application/metalink4+xml"},
        )


def _wire_http(sdk, responder):
    client = _FakeStreamClient(responder)
    sdk.http = type("F", (), {"client": staticmethod(lambda **kw: client)})()
    return client


async def test_run_one_downloads_and_moves(live_sdk):
    q = await downloads.enqueue(
        live_sdk, url=_URL, book_name="wikipedia_en_simple",
        title="Wiki", size_bytes=32,
    )
    body = _ZIM + b"Z" * 28
    _wire_http(live_sdk, lambda h: _FakeStreamResponse(200, body)).final = body
    job = await downloads.claim_next(live_sdk)
    await downloads.run_one(live_sdk, job)

    row = await _row(live_sdk, q["id"])
    assert row["status"] == "done"
    assert row["downloaded_bytes"] == 32
    final = Path(live_sdk.config.zim_dir).expanduser() / "wikipedia_en_simple.zim"
    assert final.read_bytes() == body
    assert not (final.parent / provision.INCOMING_DIRNAME
                / "wikipedia_en_simple.zim.part").exists()


async def test_run_one_resumes_with_range(live_sdk):
    q = await downloads.enqueue(
        live_sdk, url=_URL, book_name="wikipedia_en_simple",
        title="Wiki", size_bytes=20,
    )
    root = provision.ensure_zim_dir(live_sdk.config.zim_dir)
    part = root / provision.INCOMING_DIRNAME / "wikipedia_en_simple.zim.part"
    part.write_bytes(_ZIM + b"AAAAAA")            # 10 bytes already on disk

    client = _wire_http(
        live_sdk,
        lambda h: _FakeStreamResponse(
            206, b"B" * 10, headers={"content-length": "10"}
        ),
    )
    client.final = _ZIM + b"AAAAAA" + b"B" * 10
    job = await downloads.claim_next(live_sdk)
    await downloads.run_one(live_sdk, job)

    assert client.requests[-1]["headers"].get("Range") == "bytes=10-"
    final = root / "wikipedia_en_simple.zim"
    assert final.read_bytes() == _ZIM + b"AAAAAA" + b"B" * 10


async def test_run_one_restarts_when_range_ignored(live_sdk):
    await downloads.enqueue(
        live_sdk, url=_URL, book_name="wikipedia_en_simple",
        title="Wiki", size_bytes=8,
    )
    root = provision.ensure_zim_dir(live_sdk.config.zim_dir)
    part = root / provision.INCOMING_DIRNAME / "wikipedia_en_simple.zim.part"
    part.write_bytes(b"stale")

    _wire_http(live_sdk, lambda h: _FakeStreamResponse(200, _ZIM + b"RESH")).final = _ZIM + b"RESH"
    job = await downloads.claim_next(live_sdk)
    await downloads.run_one(live_sdk, job)
    assert (root / "wikipedia_en_simple.zim").read_bytes() == _ZIM + b"RESH"


async def test_run_one_failure_lands_on_row_keeps_part(live_sdk):
    q = await downloads.enqueue(
        live_sdk, url=_URL, book_name="wikipedia_en_simple",
        title="Wiki", size_bytes=8,
    )
    _wire_http(live_sdk, lambda h: _FakeStreamResponse(503, b"")).final = b"never arrives"
    job = await downloads.claim_next(live_sdk)
    await downloads.run_one(live_sdk, job)
    row = await _row(live_sdk, q["id"])
    assert row["status"] == "failed" and "503" in row["error"]


# ─── what may be installed (SIB-3 / F-P008) ──────────────────────────────

async def test_run_one_refuses_a_body_that_is_not_a_zim(live_sdk):
    """The archive host answering with something else (a metalink
    description, an error page) fails the row instead of installing it
    under a .zim name."""
    q = await downloads.enqueue(
        live_sdk, url=_URL, book_name="wikipedia_en_simple",
        title="Wiki", size_bytes=64,
    )
    _wire_http(
        live_sdk,
        lambda h: _FakeStreamResponse(
            200, b'<?xml version="1.0"?><metalink/>',
            headers={"content-length": "32",
                     "content-type": "application/metalink4+xml"},
        ),
    ).final = b"never arrives"
    job = await downloads.claim_next(live_sdk)
    await downloads.run_one(live_sdk, job)

    row = await _row(live_sdk, q["id"])
    assert row["status"] == "failed"
    assert "not a ZIM archive" in row["error"]
    root = provision.ensure_zim_dir(live_sdk.config.zim_dir)
    assert not (root / "wikipedia_en_simple.zim").exists()
    assert not (root / provision.INCOMING_DIRNAME
                / "wikipedia_en_simple.zim.part").exists()


async def test_run_one_follows_a_metalink_to_the_archive(live_sdk):
    """A library link names a .meta4 description; the archive itself is
    fetched from the mirror it lists, and the file lands without the
    .meta4 in its name."""
    meta = (
        'https://library.kiwix.org/zim/wikipedia_en_simple.zim.meta4'
    )
    q = await downloads.enqueue(
        live_sdk, url=meta, book_name="wikipedia_en_simple",
        title="Wiki", size_bytes=8,
    )
    assert q["ok"]
    body = _ZIM + b"ZIMS"
    client = _wire_http(live_sdk, lambda h: _FakeStreamResponse(200, body))
    client.metalink = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<metalink xmlns="urn:ietf:params:xml:ns:metalink"><file>'
        '<url>https://library.kiwix.org/zim/wikipedia_en_simple_2026-09.zim</url>'
        '</file></metalink>'
    ).encode()

    job = await downloads.claim_next(live_sdk)
    assert job["dest_filename"] == "wikipedia_en_simple.zim"
    await downloads.run_one(live_sdk, job)

    row = await _row(live_sdk, q["id"])
    assert row["status"] == "done", row["error"]
    assert client.requests[-1]["url"].endswith("wikipedia_en_simple_2026-09.zim")
    root = provision.ensure_zim_dir(live_sdk.config.zim_dir)
    assert (root / "wikipedia_en_simple.zim").read_bytes() == body


async def test_run_one_stops_at_the_size_ceiling(live_sdk):
    """A host that keeps sending past the size the library declared is
    cut off instead of filling the disk."""
    q = await downloads.enqueue(
        live_sdk, url=_URL, book_name="wikipedia_en_simple",
        title="Wiki", size_bytes=16,
    )
    flood = _ZIM + b"x" * (4 << 20)
    _wire_http(
        live_sdk,
        lambda h: _FakeStreamResponse(
            200, flood, headers={"content-length": "16"}
        ),
    ).final = b"never arrives"
    job = await downloads.claim_next(live_sdk)
    await downloads.run_one(live_sdk, job)

    row = await _row(live_sdk, q["id"])
    assert row["status"] == "failed"
    assert "stopped" in row["error"]
    root = provision.ensure_zim_dir(live_sdk.config.zim_dir)
    assert not (root / "wikipedia_en_simple.zim").exists()


# ─── a checksummed metalink: third-party mirrors, the bytes verified ─────

def _checksummed_metalink(body: bytes, *mirrors: str) -> bytes:
    import hashlib

    urls = "".join(f"<url>{m}</url>" for m in mirrors)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<metalink xmlns="urn:ietf:params:xml:ns:metalink"><file>'
        f"<size>{len(body)}</size>"
        f'<hash type="sha-256">{hashlib.sha256(body).hexdigest()}</hash>'
        f"{urls}</file></metalink>"
    ).encode()


@pytest.fixture
def no_dns(monkeypatch):
    from domovoi import net_safety

    real = net_safety.check_outbound_url
    monkeypatch.setattr(
        net_safety, "check_outbound_url",
        lambda url, **kw: real(url, require_resolution=False),
    )


async def _queue_meta(sdk):
    meta = "https://library.kiwix.org/zim/wikipedia_en_simple.zim.meta4"
    q = await downloads.enqueue(
        sdk, url=meta, book_name="wikipedia_en_simple", title="Wiki", size_bytes=12,
    )
    assert q["ok"]
    return q


async def test_run_one_skips_a_mirror_that_is_down_and_checks_the_bytes(live_sdk, no_dns):
    """F-P008 as the real library does it: the load balancer's metalink
    lists only mirrors on other hosts. The first is down, the second
    serves the archive, whose SHA-256 is the one the metalink states."""
    q = await _queue_meta(live_sdk)
    body = _ZIM + b"ZIMSZIMS"
    first, second = "https://down.mirror.example/w.zim", "https://up.mirror.example/w.zim"

    def responder(headers):
        url = client.requests[-1]["url"]
        return _FakeStreamResponse(503 if url == first else 200, b"" if url == first else body)

    client = _wire_http(live_sdk, responder)
    client.metalink = _checksummed_metalink(body, first, second)
    await downloads.run_one(live_sdk, await downloads.claim_next(live_sdk))

    row = await _row(live_sdk, q["id"])
    assert row["status"] == "done", row["error"]
    assert [r["url"] for r in client.requests[-2:]] == [first, second]
    root = provision.ensure_zim_dir(live_sdk.config.zim_dir)
    assert (root / "wikipedia_en_simple.zim").read_bytes() == body


async def test_run_one_refuses_bytes_that_do_not_match_the_checksum(live_sdk, no_dns):
    q = await _queue_meta(live_sdk)
    honest = _ZIM + b"ZIMSZIMS"
    swapped = _ZIM + b"EVILEVIL"                     # same size, other bytes
    client = _wire_http(live_sdk, lambda h: _FakeStreamResponse(200, swapped))
    client.metalink = _checksummed_metalink(honest, "https://mirror.example/w.zim")
    await downloads.run_one(live_sdk, await downloads.claim_next(live_sdk))

    row = await _row(live_sdk, q["id"])
    assert row["status"] == "failed"
    assert "checksum" in row["error"]
    root = provision.ensure_zim_dir(live_sdk.config.zim_dir)
    assert not (root / "wikipedia_en_simple.zim").exists()
    assert not (root / provision.INCOMING_DIRNAME / "wikipedia_en_simple.zim.part").exists()
