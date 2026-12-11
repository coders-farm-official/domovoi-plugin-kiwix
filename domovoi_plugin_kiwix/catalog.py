"""The remote library, as the Library tab's "get books" view browses it.

Everything here runs on the core and talks to the configured library
(``remote_catalog_url``, library.kiwix.org by default) through
``sdk.http``, so the household's internet answer applies and the
browser never reaches the internet itself: book icons come through
:func:`illustration` too.

* :func:`browse` — one page of books for the dashboard's paging contract
  (``limit`` + an opaque ``cursor`` in, ``items`` / ``total`` /
  ``has_more`` / ``next_cursor`` out; the same shape as Domovoi's own
  long lists). The cursor is the catalog's own ``start`` offset. Text
  search, language, category, tag and an upper size bound are the
  catalog's filters; the "1–10 GB" band's lower bound is applied here,
  reading on through the catalog (a few pages at most per call) until
  the page is full.
* Sorting (1.2.2): the library can't sort, so a sorted list (name,
  size either way, newest) is cut from the WHOLE catalog, fetched once and
  kept for a day (:func:`full_catalog`: a few thousand entries, about
  4 MB, read in pages of 500, four at a time, at most 50,000 entries).
  The same filters apply to it locally, and the page cursor is an offset
  into the sorted result, so the order is true across every page, not
  just the loaded one. With a search the default stays the library's own
  relevance order; a search with a chosen sort matches every word of it
  against the title, description and name. If the whole catalog can't be
  fetched, the list falls back to the library's own order and says that
  sorting needs the catalog (``sort_fallback``).
* :func:`refresh_catalog` — the page's "refresh catalog" button: fetch
  the whole catalog again now. One fetch at a time; at most once every
  FULL_REFRESH_MIN_SEC, whoever asks; a failure keeps the copy it has.
  :func:`catalog_status` says when the copy was fetched.
* :func:`facets` — the catalog's languages (with book counts) and
  categories, cached for an hour.
* :func:`illustration` — a book's 48 px icon, checked to be a raster
  image, cached in memory.
"""

from __future__ import annotations

import asyncio
import base64
import re
import time
from collections import OrderedDict
from typing import Any

from domovoi.sdk import PluginSDK

from domovoi_plugin_kiwix.client import CatalogEntry, KiwixClient

GIB = 2**30
# size band -> (at least, at most) bytes; None = no bound.
SIZE_BANDS: dict[str, tuple[int | None, int | None]] = {
    "": (None, None),
    "small": (None, GIB),          # under 1 GB
    "medium": (GIB, 10 * GIB),     # 1-10 GB
}
MAX_LIMIT = 50
# How far one call reads on through the catalog to fill a page whose
# band the catalog can't filter (1-10 GB): pages of SCAN_BATCH entries.
SCAN_PAGES = 4
SCAN_BATCH = 100

# Values handed to the catalog as filters: plain words only.
LANG_RE = re.compile(r"[a-z]{2,3}(,[a-z]{2,3})*")
WORD_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
UUID_RE = re.compile(r"[0-9a-fA-F-]{32,36}")

FACETS_TTL_SEC = 3600.0
ICON_CACHE_MAX = 512
ICON_MAX_BYTES = 256 * 1024
# Raster formats only (an SVG served from the dashboard's origin could
# carry script), each recognised by its first bytes, not by the label.
_ICON_MAGIC = {
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/gif": (b"GIF87a", b"GIF89a"),
    "image/webp": (b"RIFF",),
}


class BadFilter(ValueError):
    """A filter value the catalog must not be handed."""


def remote(sdk: PluginSDK) -> KiwixClient:
    return KiwixClient(
        sdk.http.client, str(sdk.config.remote_catalog_url), timeout=20.0
    )


def internet_turned_off(sdk: PluginSDK) -> bool:
    """The household answered "never" (SDK 1.4). An older core has no
    answer to give, so the fetch is simply tried."""
    conn = getattr(sdk, "connectivity", None)
    return getattr(conn, "reason", None) == "turned_off"


def entry_json(e: CatalogEntry) -> dict[str, Any]:
    """One book as the page shows it. Its icon is fetched through the
    plugin (``has_illustration``), never from the library directly."""
    return {
        "uuid": e.uuid, "name": e.name, "title": e.title,
        "description": e.description, "language": e.language,
        "category": e.category, "flavour": e.flavour,
        "size_bytes": e.size_bytes, "article_count": e.article_count,
        "updated": e.updated[:10], "pictures": e.has_pictures,
        "has_fts": e.has_fts, "download_url": e.download_url,
        "has_illustration": bool(e.illustration_path),
    }


def _clean(value: str | None, pattern: re.Pattern[str]) -> str | None:
    value = (value or "").strip()
    if not value:
        return None
    if not pattern.fullmatch(value):
        raise BadFilter(f"unusable filter value {value!r}")
    return value


# Sorts the page offers. "" / "relevance" = the library's own order.
SORTS = ("", "relevance", "name", "size_asc", "size_desc", "newest")
FULL_TTL_SEC = 24 * 3600.0
FULL_PAGE = 500
FULL_MAX_ENTRIES = 50_000
FULL_CONCURRENCY = 4
# The refresh button fetches again at most this often, however often it
# is pressed (and by however many browsers).
FULL_REFRESH_MIN_SEC = 300.0


async def browse(
    client: KiwixClient, *, q: str | None = None, lang: str | None = None,
    category: str | None = None, tag: str | None = None, size: str = "",
    sort: str = "", limit: int = 30, cursor: str | None = None,
) -> dict[str, Any] | None:
    """One page of books, sorted when asked (module docstring). None =
    the library didn't answer at all."""
    if sort not in SORTS:
        raise BadFilter(f"unknown sort {sort!r}")
    if size not in SIZE_BANDS:
        raise BadFilter(f"unknown size band {size!r}")
    lang = _clean(lang, LANG_RE)
    category = _clean(category, WORD_RE)
    tag = _clean(tag, WORD_RE)
    query = (q or "").strip()[:200] or None
    limit = max(1, min(int(limit), MAX_LIMIT))
    try:
        start = max(0, int(cursor or 0))
    except ValueError as e:
        raise BadFilter(f"unusable cursor {cursor!r}") from e
    if sort in ("", "relevance"):
        return await _browse_remote(client, query=query, lang=lang, category=category,
                                    tag=tag, size=size, limit=limit, start=start)
    whole = await full_catalog(client)
    if whole is None:
        page = await _browse_remote(client, query=query, lang=lang, category=category,
                                    tag=tag, size=size, limit=limit, start=start)
        if page is not None:
            page["sort_fallback"] = True
        return page
    entries, fetched_at = whole
    matches = sort_entries(
        [e for e in entries if _matches(e, query=query, lang=lang, category=category,
                                        tag=tag, size=size)],
        sort,
    )
    chunk = matches[start:start + limit]
    end = start + len(chunk)
    has_more = end < len(matches)
    return {
        "items": [entry_json(e) for e in chunk],
        "total": len(matches),
        "has_more": has_more,
        "next_cursor": str(end) if has_more else None,
        "unavailable": None,
        "sort_fallback": False,
        "catalog_books": len(entries),
        "catalog_fetched_at": fetched_at,
    }


def _matches(e: CatalogEntry, *, query: str | None, lang: str | None,
             category: str | None, tag: str | None, size: str) -> bool:
    """The library's filters, applied to a catalog entry here."""
    if lang:
        mine = {c.strip().lower() for c in e.language.split(",")}
        if not mine & set(lang.split(",")):
            return False
    if category and e.category.lower() != category.lower():
        return False
    if tag and tag.lower() not in {t.lower() for t in e.tags}:
        return False
    at_least, at_most = SIZE_BANDS[size]
    if at_least is not None and e.size_bytes < at_least:
        return False
    if at_most is not None and e.size_bytes > at_most:
        return False
    if query:
        hay = f"{e.title} {e.description} {e.name}".casefold()
        if not all(word in hay for word in query.casefold().split()):
            return False
    return True


def sort_entries(entries: list[CatalogEntry], sort: str) -> list[CatalogEntry]:
    """Sorted for the page; ties fall back to the title, then the id, so
    the order (and so the paging) is stable."""
    def title(e: CatalogEntry) -> tuple[str, str]:
        return (e.title.casefold(), e.uuid)

    if sort == "name":
        return sorted(entries, key=title)
    if sort == "size_asc":       # an unknown size goes last
        return sorted(entries, key=lambda e: (e.size_bytes <= 0, e.size_bytes, *title(e)))
    if sort == "size_desc":
        return sorted(entries, key=lambda e: (-e.size_bytes, *title(e)))
    if sort == "newest":
        return sorted(sorted(entries, key=title), key=lambda e: e.updated, reverse=True)
    return list(entries)


# base_url -> (monotonic time, wall time ISO, entries)
_FULL: dict[str, tuple[float, str, list[CatalogEntry]]] = {}
_FULL_LOCKS: dict[tuple[int, str], asyncio.Lock] = {}


def _full_lock(base_url: str) -> asyncio.Lock:
    key = (id(asyncio.get_running_loop()), base_url)
    lock = _FULL_LOCKS.get(key)
    if lock is None:
        lock = _FULL_LOCKS[key] = asyncio.Lock()
    return lock


def _age(hit: tuple[float, str, list[CatalogEntry]] | None) -> float | None:
    return None if hit is None else time.monotonic() - hit[0]


async def full_catalog(client: KiwixClient) -> tuple[list[CatalogEntry], str] | None:
    """Every book the library lists and when it was fetched, kept a day.
    One fetch at a time per library; a fetch that fails part way is not
    kept, and the last good copy is used instead (None when there is
    none)."""
    base = client.base_url
    age = _age(_FULL.get(base))
    if age is not None and age < FULL_TTL_SEC:
        hit = _FULL[base]
        return hit[2], hit[1]
    async with _full_lock(base):
        hit = _FULL.get(base)
        age = _age(hit)
        if age is not None and age < FULL_TTL_SEC:
            return hit[2], hit[1]
        return await _fetch_and_keep(client, hit)


async def _fetch_and_keep(client: KiwixClient, hit) -> tuple[list[CatalogEntry], str] | None:
    got = await _fetch_whole(client)
    if got is None:
        return (hit[2], hit[1]) if hit is not None else None
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    _FULL[client.base_url] = (time.monotonic(), stamp, got)
    return got, stamp


def catalog_status(base_url: str) -> dict[str, Any]:
    """When the kept copy was fetched (None: never), how many books it
    has, and whether a fetch is running right now."""
    hit = _FULL.get(base_url)
    running = any(lock.locked() for (_loop, base), lock in _FULL_LOCKS.items()
                  if base == base_url)
    return {"fetched_at": hit[1] if hit else None,
            "books": len(hit[2]) if hit else None,
            "refreshing": running}


async def refresh_catalog(client: KiwixClient) -> dict[str, Any]:
    """The refresh button: fetch the whole catalog again now. Answers
    ``refreshed`` true with the new copy's time; or false with a plain
    ``reason`` (another fetch is running, the copy is newer than
    FULL_REFRESH_MIN_SEC, or the library didn't answer, in which case the
    old copy is kept and still used)."""
    base = client.base_url
    lock = _full_lock(base)
    if lock.locked():
        return {**catalog_status(base), "refreshed": False, "busy": True,
                "reason": "the catalog is already being fetched"}
    reason: str | None = None
    async with lock:
        hit = _FULL.get(base)
        age = _age(hit)
        if age is not None and age < FULL_REFRESH_MIN_SEC:
            wait = int((FULL_REFRESH_MIN_SEC - age) // 60) + 1
            reason = (f"the catalog was fetched less than "
                      f"{int(FULL_REFRESH_MIN_SEC // 60)} minutes ago; "
                      f"try again in {wait} min")
        else:
            got = await _fetch_whole(client)
            if got is None:
                reason = ("the Kiwix library didn't answer"
                          + ("; keeping the copy fetched before" if hit else ""))
            else:
                stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
                _FULL[base] = (time.monotonic(), stamp, got)
    return {**catalog_status(base), "refreshed": reason is None, "busy": False,
            "reason": reason}


async def _fetch_whole(client: KiwixClient) -> list[CatalogEntry] | None:
    first = await client.catalog_page(count=FULL_PAGE, start=0)
    if first is None:
        return None
    entries, total = first
    total = min(int(total), FULL_MAX_ENTRIES)
    gate = asyncio.Semaphore(FULL_CONCURRENCY)

    async def one(start: int):
        async with gate:
            return await client.catalog_page(count=FULL_PAGE, start=start)

    pages = await asyncio.gather(*(one(s) for s in range(FULL_PAGE, total, FULL_PAGE)))
    if any(p is None for p in pages):
        return None
    seen: set[str] = set()
    out: list[CatalogEntry] = []
    for entry in [*entries, *(e for page in pages for e in page[0])]:
        key = entry.uuid or f"{entry.name}|{entry.download_url}"
        if key in seen:
            continue
        seen.add(key)
        out.append(entry)
        if len(out) >= FULL_MAX_ENTRIES:
            break
    return out


async def _browse_remote(
    client: KiwixClient, *, query: str | None, lang: str | None,
    category: str | None, tag: str | None, size: str, limit: int, start: int,
) -> dict[str, Any] | None:
    """The library's own order, a page at a time (1.2.0's browse): None =
    no answer to the first read; a later read failing ends the page early
    with the cursor where it stopped."""
    at_least, at_most = SIZE_BANDS[size]
    batch = limit if at_least is None else SCAN_BATCH

    items: list[CatalogEntry] = []
    total = 0
    exhausted = False
    for page_no in range(1 if at_least is None else SCAN_PAGES):
        page = await client.catalog_page(
            lang=lang, query=query, category=category, tag=tag,
            maxsize=at_most, count=batch, start=start,
        )
        if page is None:
            if page_no == 0:
                return None
            break
        entries, total = page
        for i, entry in enumerate(entries):
            if at_least is not None and entry.size_bytes < at_least:
                continue
            items.append(entry)
            if len(items) == limit:
                start += i + 1
                break
        else:
            start += len(entries)
            if len(entries) < batch or start >= total:
                exhausted = True
                break
            continue
        break                       # the page is full
    has_more = not exhausted and start < total
    return {
        "items": [entry_json(e) for e in items],
        # The catalog's count is exact only when it did all the filtering.
        "total": total if at_least is None else None,
        "has_more": has_more,
        "next_cursor": str(start) if has_more else None,
        "unavailable": None,
    }


_FACETS: dict[str, tuple[float, dict[str, Any]]] = {}


async def facets(client: KiwixClient) -> dict[str, Any] | None:
    """Languages (most books first) and categories; None = no answer."""
    hit = _FACETS.get(client.base_url)
    if hit is not None and time.monotonic() - hit[0] < FACETS_TTL_SEC:
        return hit[1]
    langs = await client.languages()
    cats = await client.categories()
    if langs is None and cats is None:
        return None
    body = {
        "languages": [
            {"code": lang.code, "name": lang.name, "count": lang.count}
            for lang in sorted(langs or [], key=lambda x: (-x.count, x.name))
        ],
        "categories": sorted(set(cats or []), key=str.lower),
        "unavailable": None,
    }
    if langs is not None and cats is not None:
        _FACETS[client.base_url] = (time.monotonic(), body)
    return body


_ICONS: OrderedDict[str, tuple[bytes, str]] = OrderedDict()


def _raster_kind(data: bytes) -> str | None:
    for kind, magics in _ICON_MAGIC.items():
        if any(data.startswith(m) for m in magics):
            if kind == "image/webp" and data[8:12] != b"WEBP":
                continue
            return kind
    return None


async def illustration(client: KiwixClient, uuid: str) -> dict[str, str] | None:
    """``{"type", "data"}`` (base64) for a book's 48 px icon, or None when
    the library has none, didn't answer, or sent something that isn't a
    small raster image."""
    if not UUID_RE.fullmatch(uuid or ""):
        raise BadFilter("unusable book id")
    key = f"{client.base_url}|{uuid.lower()}"
    hit = _ICONS.get(key)
    if hit is None:
        got = await client.illustration(uuid.lower())
        if got is None:
            return None
        data, _label = got
        kind = _raster_kind(data)
        if kind is None or len(data) > ICON_MAX_BYTES:
            return None
        hit = (data, kind)
        _ICONS[key] = hit
        while len(_ICONS) > ICON_CACHE_MAX:
            _ICONS.popitem(last=False)
    else:
        _ICONS.move_to_end(key)
    data, kind = hit
    return {"type": kind, "data": base64.b64encode(data).decode("ascii")}
