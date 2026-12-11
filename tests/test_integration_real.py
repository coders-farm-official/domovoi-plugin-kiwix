"""OPT-IN integration smoke against REAL kiwix-serve + a real ZIM.

Run with ``KIWIX_INTEGRATION=1 pytest tests/test_integration_real.py``
(needs docker, network on first run to fetch the ~1 MB Ray Charles
test archive, and port 9468 free). This is the authoritative check of
every external claim the plugin depends on — it has already caught:

* the image entrypoint pins ``--port=8080`` (own --port → usage+exit);
* ``books.name`` rejects the ``-z`` date-stripped alias → ``books.id``;
* void tags inflating the extractor's skip depth (whole body swallowed);
* skin classes like ``vector-toc-not-available`` on ``<html>``.
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from domovoi_plugin_kiwix import extract
from domovoi_plugin_kiwix.client import KiwixClient

pytestmark = pytest.mark.skipif(
    os.environ.get("KIWIX_INTEGRATION") != "1",
    reason="opt-in: set KIWIX_INTEGRATION=1 (needs docker + network)",
)

PORT = 9468
CONTAINER = "domovoi-kiwix-it"
IMAGE = "ghcr.io/kiwix/kiwix-serve:latest"
FIXTURES = Path(__file__).parent / ".zim-fixtures"


def _factory(**kwargs):
    kwargs.setdefault("timeout", 30.0)
    kwargs.setdefault("follow_redirects", True)
    return httpx.AsyncClient(**kwargs)


async def _ensure_fixture() -> Path:
    FIXTURES.mkdir(exist_ok=True)
    existing = list(FIXTURES.glob("*.zim"))
    if existing:
        return existing[0]
    remote = KiwixClient(_factory, "https://library.kiwix.org", timeout=30.0)
    entries = await remote.catalog_entries(query="ray charles", lang="eng", count=10)
    entry = min((e for e in entries if e.download_url), key=lambda e: e.size_bytes)
    url = entry.download_url.removesuffix(".meta4")
    dest = FIXTURES / url.rsplit("/", 1)[-1]
    async with httpx.AsyncClient(follow_redirects=True, timeout=None) as c:
        async with c.stream("GET", url) as resp:
            assert resp.status_code == 200
            with open(dest, "wb") as fh:
                async for chunk in resp.aiter_bytes(1 << 20):
                    fh.write(chunk)
    return dest


async def test_full_retrieval_pipeline_against_real_server():
    zim = await _ensure_fixture()
    subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True)
    run = subprocess.run(
        ["docker", "run", "-d", "--name", CONTAINER,
         "-p", f"{PORT}:8080",
         "-v", f"{FIXTURES.resolve().as_posix()}:/data:ro",
         IMAGE, "-z", "-k", "--searchLimit=8", f"/data/{zim.name}"],
        capture_output=True, text=True,
    )
    assert run.returncode == 0, run.stderr
    try:
        local = KiwixClient(_factory, f"http://127.0.0.1:{PORT}", timeout=10.0)
        total = None
        for _ in range(30):
            total = await local.total_books()
            if total:
                break
            time.sleep(1)
        assert total == 1

        (book,) = await local.catalog_entries()
        assert book.uuid and book.language.startswith("en")

        hits = await local.search("piano", book_ids=[book.uuid], page_length=5)
        assert hits, "FTS returned nothing for 'piano' on the Ray Charles ZIM"

        html = await local.raw_content(hits[0].book, hits[0].path)
        assert html and len(html) > 500

        lead = extract.lead(html)
        assert len(lead) > 60, f"extractor failed on real article: {lead!r}"
        ctx = extract.build_context(html, "piano blues records")
        assert len(ctx) > 200
    finally:
        subprocess.run(["docker", "rm", "-f", CONTAINER], capture_output=True)
