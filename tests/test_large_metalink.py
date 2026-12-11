"""1.2.1: a big archive's download description, and a checksum from the
library's own .sha256 file.

Owner's install, 2026-10-17: "Wikipedia" from the get books tab failed
with "the download description offered no archive on
lb.download.kiwix.org and no checksum to check a mirror against". The
metalink DID state a SHA-256: a metalink lists a SHA-1 for every 4 MiB
piece, so the full English Wikipedia's is 1.8 MB (maxi; nopic 756 KB),
and 1.2.0 read only its first 256 KB. The cut document failed to parse
and read as "no URLs, no checksum". Measured against library.kiwix.org
the same day: every description it serves carries <hash type="sha-256">
under <file> (plus md5 and sha-1, never used), and lists only mirrors on
other hosts; download.kiwix.org publishes <archive>.sha256 beside each
archive (via a 301 to lb.download.kiwix.org).
"""

from __future__ import annotations

import hashlib
from typing import Any

import pytest

from domovoi_plugin_kiwix import downloads

LB = "https://lb.download.kiwix.org/zim/wikipedia/"
META = LB + "wikipedia_en_all_maxi_2026-08.zim.meta4"
ARCHIVE = "wikipedia_en_all_maxi_2026-08.zim"
SHA = hashlib.sha256(b"the archive").hexdigest()
MIRRORS = (
    "https://wi.mirror.driftle.ss/kiwix/zim/wikipedia/" + ARCHIVE,
    "https://dumps.wikimedia.org/kiwix/zim/wikipedia/" + ARCHIVE,
    "http://plain.mirror.example/kiwix/" + ARCHIVE,          # not https: never used
)


def _metalink(*, sha: str | None = SHA, pieces: int = 30_000, size: int = 127_418_088_448) -> bytes:
    """Shaped like library.kiwix.org's MirrorBrain output."""
    hashes = ['<hash type="md5">4fe20480dab9d5eca786330f64b9604f</hash>',
              '<hash type="sha-1">1ffdf892b274210db799ab9b69a83b926cd1fe1d</hash>']
    if sha:
        hashes.append(f'<hash type="sha-256">{sha}</hash>')
    piece_hashes = "\n".join(
        f"      <hash>{hashlib.sha1(str(i).encode()).hexdigest()}</hash>" for i in range(pieces)
    )
    urls = "\n".join(f'    <url location="us" priority="{i + 1}">{u}</url>'
                     for i, u in enumerate(MIRRORS))
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<metalink xmlns="urn:ietf:params:xml:ns:metalink">
  <generator>MirrorBrain/2.19.0</generator>
  <origin dynamic="true">{META}</origin>
  <publisher><name>Kiwix project</name><url>https://kiwix.org</url></publisher>
  <file name="{ARCHIVE}">
    <size>{size}</size>
    <!-- internal id: 9903 -->
    {''.join(hashes)}
    <pieces length="4194304" type="sha-1">
{piece_hashes}
    </pieces>
{urls}
  </file>
</metalink>""".encode()


class _Resp:
    def __init__(self, status: int, content: bytes = b""):
        self.status_code = status
        self.content = content
        self.headers: dict[str, str] = {}


class _Library:
    """The library's download host: the metalink, and maybe a .sha256."""

    def __init__(self, metalink: bytes, sidecar: bytes | None = None):
        self.metalink = metalink
        self.sidecar = sidecar
        self.gets: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, headers=None, params=None, follow_redirects=True):
        self.gets.append(url)
        if url.endswith(".meta4"):
            return _Resp(200, self.metalink)
        if url.endswith(".sha256") and self.sidecar is not None:
            return _Resp(200, self.sidecar)
        return _Resp(404)


@pytest.fixture
def library(stub_sdk, monkeypatch):
    """resolve_archive against a fake download host; mirrors resolve as
    public (no DNS in tests)."""
    async def fetchable(url: str) -> bool:
        return url.startswith("https://")

    monkeypatch.setattr(downloads, "_mirror_is_fetchable", fetchable)

    def wire(lib: _Library) -> _Library:
        stub_sdk.http = type("H", (), {"client": staticmethod(lambda **kw: lib)})()
        return lib

    return stub_sdk, wire


def test_the_real_size_of_a_big_description_is_well_past_the_old_cap():
    body = _metalink()
    assert len(body) > 256 * 1024                     # what 1.2.0 cut
    assert len(body) < downloads.METALINK_MAX_BYTES


async def test_a_big_description_is_read_whole_and_its_sha256_trusted(library):
    sdk, wire = library
    lib = wire(_Library(_metalink()))
    source = await downloads.resolve_archive(sdk, META)
    assert source.sha256 == SHA and source.size == 127_418_088_448
    assert source.urls == MIRRORS[:2]                 # https mirrors, in the library's order
    assert lib.gets == [META]                         # no checksum file needed


def test_piece_hashes_and_weaker_hashes_are_never_the_files_checksum():
    meta = downloads.parse_metalink(_metalink(sha=None, pieces=5))
    assert meta.sha256 is None and len(meta.urls) == 3
    assert "https://kiwix.org" not in meta.urls       # the publisher's home page


async def test_without_one_in_the_description_the_librarys_sha256_file_is_used(library):
    sdk, wire = library
    lib = wire(_Library(_metalink(sha=None),
                        sidecar=f"{SHA}  {ARCHIVE}\n".encode()))
    source = await downloads.resolve_archive(sdk, META)
    assert source.sha256 == SHA and source.urls == MIRRORS[:2]
    assert lib.gets == [META, LB + ARCHIVE + ".sha256"]


@pytest.mark.parametrize("sidecar", [
    f"{SHA}  some_other_archive.zim\n".encode(),       # names another file
    b"<html>not found</html>",
    b"not-a-hash  " + ARCHIVE.encode(),
    None,                                              # no file at all (404)
], ids=["other-file", "html", "garbage", "missing"])
async def test_no_checksum_anywhere_is_a_plain_refusal(library, sidecar):
    sdk, wire = library
    wire(_Library(_metalink(sha=None), sidecar=sidecar))
    with pytest.raises(RuntimeError) as err:
        await downloads.resolve_archive(sdk, META)
    msg = str(err.value)
    assert "published no checksum" in msg
    assert f"Download {ARCHIVE} yourself" in msg and "archive folder" in msg


async def test_the_checksum_file_is_asked_for_over_https_only(library):
    sdk, wire = library
    plain = META.replace("https://", "http://")
    lib = wire(_Library(_metalink(sha=None), sidecar=f"{SHA}  {ARCHIVE}".encode()))
    with pytest.raises(RuntimeError):
        await downloads.resolve_archive(sdk, plain)
    assert not any(g.endswith(".sha256") for g in lib.gets)


async def test_a_description_cut_short_says_so(library):
    sdk, wire = library
    wire(_Library(_metalink()[:200_000]))
    with pytest.raises(RuntimeError) as err:
        await downloads.resolve_archive(sdk, META)
    assert "couldn't be read" in str(err.value) and "nothing was downloaded" in str(err.value)


async def test_a_description_over_the_cap_is_refused_not_cut(library, monkeypatch):
    sdk, wire = library
    monkeypatch.setattr(downloads, "METALINK_MAX_BYTES", 64 * 1024)
    wire(_Library(_metalink()))
    with pytest.raises(RuntimeError) as err:
        await downloads.resolve_archive(sdk, META)
    assert "larger than" in str(err.value)


@pytest.mark.parametrize("text, name, want", [
    (f"{SHA}  {ARCHIVE}\n", ARCHIVE, SHA),
    (f"{SHA} *{ARCHIVE}", ARCHIVE, SHA),               # sha256sum's binary marker
    (f"{SHA.upper()}", ARCHIVE, SHA),                   # a bare hash
    (f"{SHA}  other.zim", ARCHIVE, None),
    ("", ARCHIVE, None),
])
def test_parse_sidecar(text: str, name: str, want: Any):
    assert downloads.parse_sidecar(text, name) == want


# ─── retry: a failed row, queued again as itself ─────────────────────────

from sqlalchemy import text  # noqa: E402

from tests.conftest import requires_db  # noqa: E402

LIB_META = "https://library.kiwix.org/zim/gutenberg_en_lcc-n_2026-03.zim.meta4"


async def _failed_row(sdk, book="gutenberg_en_lcc-n") -> int:
    q = await downloads.enqueue(sdk, url=LIB_META, book_name=book, title="Gutenberg", size_bytes=10)
    assert q["ok"], q
    async with sdk.db.session_scope() as s:
        await s.execute(text(
            "UPDATE plugin_kiwix.kiwix_downloads SET status = 'failed', "
            "error = 'the download description offered no archive' WHERE id = :i"), {"i": q["id"]})
    return q["id"]


@requires_db
async def test_retry_puts_the_same_row_back_in_the_queue(live_sdk):
    rid = await _failed_row(live_sdk)
    assert (await downloads.retry(live_sdk, rid)) == {"ok": True, "id": rid}
    async with live_sdk.db.session_scope() as s:
        row = (await s.execute(text(
            "SELECT status, error FROM plugin_kiwix.kiwix_downloads WHERE id = :i"), {"i": rid})).first()
    assert tuple(row) == ("pending", None)
    assert ("downloads_changed", "retried") in live_sdk.realtime.notified
    assert (await downloads.claim_next(live_sdk))["id"] == rid


@requires_db
async def test_retry_only_a_failed_row(live_sdk):
    rid = await _failed_row(live_sdk)
    await downloads.retry(live_sdk, rid)
    again = await downloads.retry(live_sdk, rid)          # now pending
    assert again["ok"] is False and again["status"] == 404
    assert (await downloads.retry(live_sdk, 999999))["status"] == 404


@requires_db
async def test_retry_refuses_a_book_already_queued_under_another_row(live_sdk):
    rid = await _failed_row(live_sdk)
    other = await downloads.enqueue(live_sdk, url=LIB_META, book_name="gutenberg_en_lcc-n",
                                    title="Gutenberg", size_bytes=10)
    assert other["ok"]
    got = await downloads.retry(live_sdk, rid)
    assert got["ok"] is False and "already queued" in got["error"]


@requires_db
async def test_retry_rechecks_that_the_library_still_offers_the_url(live_sdk, monkeypatch):
    rid = await _failed_row(live_sdk)

    async def refused(sdk, url, book):
        return f"{book} is not listed by the library"

    monkeypatch.setattr(downloads, "check_download_url", refused)
    got = await downloads.retry(live_sdk, rid)
    assert got["status"] == 400 and "get it again from the catalog" in got["error"]
