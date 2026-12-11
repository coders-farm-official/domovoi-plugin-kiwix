"""1.2.2: sorting the catalog, honestly, and the refresh catalog button.

The library can't sort by size (or name, or date), so a sorted list is
cut from the whole catalog, fetched once and kept a day; the filters
apply to it here and the cursor is an offset into the sorted result, so
page two continues the same order. A search keeps the library's own
relevance by default. With no whole catalog the list falls back to the
library's order and says so. The refresh button fetches again: one fetch
at a time, at most every few minutes, the old copy kept on failure.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from domovoi_plugin_kiwix import catalog
from domovoi_plugin_kiwix import core as core_mod
from domovoi_plugin_kiwix import web as web_mod
from domovoi_plugin_kiwix.client import CatalogEntry

GIB = catalog.GIB


def _book(i: int, *, size: int, title: str | None = None, lang: str = "eng",
          category: str = "", tags: tuple[str, ...] = (), updated: str = "2026-01-01",
          description: str = "") -> CatalogEntry:
    return CatalogEntry(
        uuid=f"u{i:04d}", name=f"book_{i}", title=title or f"Book {i:04d}",
        description=description, language=lang, category=category, tags=tags,
        size_bytes=size, updated=updated,
        download_url=f"https://lb.download.kiwix.org/zim/b{i}.zim.meta4",
    )


class _Library:
    """catalog_page over a list in the library's own (arbitrary) order."""

    def __init__(self, books: list[CatalogEntry], *, base: str = "https://lib.example",
                 fail_starts: set[int] | None = None, delay: float = 0.0):
        self.books = books
        self.base_url = base
        self.fail_starts = fail_starts or set()
        self.delay = delay
        self.asked: list[dict[str, Any]] = []
        self.in_flight = 0
        self.peak = 0

    async def catalog_page(self, **kw):
        self.asked.append(kw)
        self.in_flight += 1
        self.peak = max(self.peak, self.in_flight)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            if kw["start"] in self.fail_starts:
                return None
            pool = self.books
            if kw.get("query"):
                pool = [b for b in pool if kw["query"].lower() in b.title.lower()]
            start, count = kw["start"], kw["count"]
            return pool[start:start + count], len(pool)
        finally:
            self.in_flight -= 1


@pytest.fixture(autouse=True)
def fresh_cache():
    catalog._FULL.clear()
    catalog._FULL_LOCKS.clear()
    yield
    catalog._FULL.clear()
    catalog._FULL_LOCKS.clear()


def _shuffled(n: int) -> list[CatalogEntry]:
    """Sizes and dates out of order, as the library lists them."""
    return [_book(i, size=((i * 7919) % n + 1) * 10_000_000, updated=f"2026-{(i % 12) + 1:02d}-01")
            for i in range(n)]


# ─── the whole catalog ───────────────────────────────────────────────────


async def test_the_whole_catalog_is_read_in_pages_four_at_a_time_and_kept():
    lib = _Library(_shuffled(2300), delay=0.01)
    entries, stamp = await catalog.full_catalog(lib)
    assert len(entries) == 2300 and stamp.endswith("Z")
    assert {a["count"] for a in lib.asked} == {catalog.FULL_PAGE}
    assert lib.peak <= catalog.FULL_CONCURRENCY
    asked = len(lib.asked)
    await catalog.full_catalog(lib)
    assert len(lib.asked) == asked                       # kept for the day


async def test_a_fetch_that_fails_part_way_is_not_kept():
    lib = _Library(_shuffled(1200), fail_starts={1000})
    assert await catalog.full_catalog(lib) is None
    assert lib.base_url not in catalog._FULL


async def test_the_whole_catalog_is_capped(monkeypatch):
    monkeypatch.setattr(catalog, "FULL_MAX_ENTRIES", 700)
    lib = _Library(_shuffled(2000))
    entries, _ = await catalog.full_catalog(lib)
    assert len(entries) == 700
    assert max(a["start"] for a in lib.asked) < 700


# ─── sorting across every page ───────────────────────────────────────────


@pytest.mark.parametrize("sort, key", [
    ("size_asc", lambda b: b["size_bytes"]),
    ("size_desc", lambda b: -b["size_bytes"]),
    ("name", lambda b: b["title"].casefold()),
])
async def test_a_sort_holds_across_pages(sort, key):
    lib = _Library(_shuffled(130))
    seen: list[dict] = []
    cursor = None
    while True:
        page = await catalog.browse(lib, sort=sort, limit=50, cursor=cursor)
        assert page["total"] == 130 and page["sort_fallback"] is False
        seen += page["items"]
        if not page["has_more"]:
            break
        cursor = page["next_cursor"]
    assert len(seen) == 130 and len({b["uuid"] for b in seen}) == 130
    assert [key(b) for b in seen] == sorted(key(b) for b in seen)


async def test_newest_first():
    lib = _Library([_book(1, size=1, updated="2025-03-01"), _book(2, size=1, updated="2026-09-01"),
                    _book(3, size=1, updated="2026-01-01")])
    page = await catalog.browse(lib, sort="newest")
    assert [b["name"] for b in page["items"]] == ["book_2", "book_3", "book_1"]


async def test_filters_and_search_combine_with_a_sort():
    books = [
        _book(1, size=3 * GIB, title="WikiMed", lang="eng", category="wikipedia", tags=("medical",)),
        _book(2, size=200 * 2**20, title="WikiMed mini", lang="eng", category="wikipedia", tags=("medical",)),
        _book(3, size=500 * 2**20, title="Wikipédia médicale", lang="fra", category="wikipedia", tags=("medical",)),
        _book(4, size=900 * 2**20, title="TED medicine", lang="eng,spa,fra", category="ted", tags=("medical",)),
        _book(5, size=100 * 2**20, title="Python Docs", lang="eng", tags=("devdocs",),
              description="Python documentation"),
    ]
    lib = _Library(books)

    async def names(**kw):
        page = await catalog.browse(lib, sort="size_asc", **kw)
        return [b["name"] for b in page["items"]]

    assert await names(lang="eng") == ["book_5", "book_2", "book_4", "book_1"]
    assert await names(lang="fra") == ["book_3", "book_4"]        # a many-language book counts
    assert await names(category="wikipedia", lang="eng") == ["book_2", "book_1"]
    assert await names(tag="medical", size="small") == ["book_2", "book_3", "book_4"]
    assert await names(tag="medical", size="medium") == ["book_1"]
    assert await names(q="python documentation") == ["book_5"]     # every word, anywhere
    assert await names(q="wikimed", tag="medical", size="small") == ["book_2"]


async def test_a_search_keeps_the_librarys_relevance_by_default():
    lib = _Library(_shuffled(20))
    page = await catalog.browse(lib, q="Book 001", limit=5)
    assert lib.asked[-1]["query"] == "Book 001"                   # the library was asked
    assert "catalog_books" not in page and lib.base_url not in catalog._FULL


async def test_no_whole_catalog_falls_back_to_the_librarys_order_and_says_so():
    lib = _Library(_shuffled(600), fail_starts={500})
    page = await catalog.browse(lib, sort="size_asc", limit=10)
    assert page["sort_fallback"] is True
    assert [b["name"] for b in page["items"]] == [f"book_{i}" for i in range(10)]


async def test_an_unknown_sort_is_refused():
    with pytest.raises(catalog.BadFilter):
        await catalog.browse(_Library([]), sort="random")


# ─── the refresh catalog button ──────────────────────────────────────────


async def test_refresh_fetches_and_says_when():
    lib = _Library(_shuffled(10))
    got = await catalog.refresh_catalog(lib)
    assert got["refreshed"] is True and got["books"] == 10 and got["fetched_at"]
    assert got["reason"] is None and got["refreshing"] is False


async def test_refresh_is_rate_limited(monkeypatch):
    lib = _Library(_shuffled(10))
    await catalog.refresh_catalog(lib)
    asked = len(lib.asked)
    again = await catalog.refresh_catalog(lib)
    assert again["refreshed"] is False and "try again in" in again["reason"]
    assert len(lib.asked) == asked                                # nothing sent
    # Past the limit it fetches again.
    t, stamp, entries = catalog._FULL[lib.base_url]
    catalog._FULL[lib.base_url] = (t - catalog.FULL_REFRESH_MIN_SEC - 1, stamp, entries)
    assert (await catalog.refresh_catalog(lib))["refreshed"] is True


async def test_refresh_never_runs_twice_at_once():
    lib = _Library(_shuffled(1100), delay=0.05)
    first = asyncio.create_task(catalog.refresh_catalog(lib))
    await asyncio.sleep(0.01)
    assert catalog.catalog_status(lib.base_url)["refreshing"] is True
    second = await catalog.refresh_catalog(lib)
    assert second["busy"] is True and second["refreshed"] is False
    assert (await first)["refreshed"] is True
    assert len(lib.asked) == 3                                    # one fetch: 3 pages


async def test_a_failed_refresh_keeps_the_old_copy():
    lib = _Library(_shuffled(10))
    await catalog.refresh_catalog(lib)
    t, stamp, entries = catalog._FULL[lib.base_url]
    catalog._FULL[lib.base_url] = (t - catalog.FULL_REFRESH_MIN_SEC - 1, stamp, entries)
    lib.fail_starts = {0}
    got = await catalog.refresh_catalog(lib)
    assert got["refreshed"] is False and "keeping the copy" in got["reason"]
    assert got["fetched_at"] == stamp and got["books"] == 10
    page = await catalog.browse(lib, sort="name", limit=3)       # still sorted from it
    assert page["sort_fallback"] is False and page["total"] == 10


# ─── routes ──────────────────────────────────────────────────────────────


@pytest.fixture
def core_client(stub_sdk, monkeypatch):
    lib = _Library(_shuffled(12), base=str(stub_sdk.config.remote_catalog_url).rstrip("/"))
    monkeypatch.setattr(catalog, "remote", lambda sdk: lib)
    app = FastAPI()
    app.include_router(core_mod._build_core_router(stub_sdk), prefix="/v1/plugins/kiwix")
    return stub_sdk, lib, TestClient(app)


def test_core_status_refresh_and_sorted_page(core_client):
    sdk, lib, client = core_client
    assert client.get("/v1/plugins/kiwix/remote-catalog/status").json()["fetched_at"] is None
    got = client.post("/v1/plugins/kiwix/remote-catalog/refresh").json()
    assert got["refreshed"] is True and got["books"] == 12
    status = client.get("/v1/plugins/kiwix/remote-catalog/status").json()
    assert status["fetched_at"] == got["fetched_at"] and status["internet_off"] is False
    page = client.get("/v1/plugins/kiwix/remote-catalog?sort=size_desc&limit=4").json()
    sizes = [b["size_bytes"] for b in page["items"]]
    assert sizes == sorted(sizes, reverse=True) and page["total"] == 12
    assert client.get("/v1/plugins/kiwix/remote-catalog?sort=random").status_code == 400


def test_core_refresh_respects_the_internet_setting(core_client):
    sdk, lib, client = core_client
    sdk.connectivity = SimpleNamespace(online=False, reason="turned_off")
    got = client.post("/v1/plugins/kiwix/remote-catalog/refresh").json()
    assert got["refreshed"] is False and got["internet_off"] is True
    assert "turned off" in got["reason"] and lib.asked == []
    assert client.get("/v1/plugins/kiwix/remote-catalog/status").json()["internet_off"] is True


class _Core:
    def __init__(self) -> None:
        self.fail = False
        self.posts: list[tuple[str, bool]] = []
        self.gets: list[tuple[str, Any]] = []

    async def get(self, path, *, params=None):
        if self.fail:
            raise RuntimeError("core service unreachable")
        self.gets.append((path, params))
        return {"fetched_at": "2026-10-17T09:00:00Z", "books": 3658, "refreshing": False,
                "internet_off": False}

    async def post_admin(self, path, *, json=None, request=None):
        self.posts.append((path, request is not None))
        return {"refreshed": True}


def test_the_dashboard_hop_passes_the_sort_and_the_refresh():
    ctx = SimpleNamespace(slug="kiwix", core=_Core(), routers=[],
                          db_session_scope=None)
    ctx.add_router = ctx.routers.append
    web_mod.register_web(ctx)
    app = FastAPI()
    app.include_router(ctx.routers[0], prefix="/api/plugins/kiwix")
    client = TestClient(app)
    client.get("/api/plugins/kiwix/remote-catalog?sort=size_asc&lang=eng")
    assert ctx.core.gets[-1][1] == {"limit": 30, "lang": "eng", "sort": "size_asc"}
    assert client.get("/api/plugins/kiwix/catalog-status").json()["books"] == 3658
    assert client.post("/api/plugins/kiwix/catalog-refresh").json()["refreshed"] is True
    assert ctx.core.posts == [("remote-catalog/refresh", True)]   # credential forwarded
    ctx.core.fail = True
    assert client.get("/api/plugins/kiwix/catalog-status").json()["core_offline"] is True
