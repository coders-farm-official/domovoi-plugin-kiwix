"""1.2.0: the "get books" view's catalog (catalog.py and its routes).

* KiwixClient reads a catalog page with its total, each book's flavour,
  date, pictures and icon, the languages and categories feeds, and a
  book's icon; the filters reach the library as its own parameters.
* ``browse`` speaks the dashboard's paging contract (limit + cursor in;
  items, total, has_more, next_cursor out); the 1-10 GB band reads on
  through the catalog to fill a page.
* Icons come through the plugin: raster images only, cached; the
  dashboard hop hands them to the browser as images with a week's cache.
* Shapes are pinned to library.kiwix.org's answers (checked 2026-10-17).
"""

from __future__ import annotations

import base64
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from domovoi_plugin_kiwix import catalog
from domovoi_plugin_kiwix import core as core_mod
from domovoi_plugin_kiwix import web as web_mod
from domovoi_plugin_kiwix.client import CatalogEntry, CatalogLanguage, KiwixClient

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 40
UUID = "1f8cf2fe-e076-e018-2e09-004387350cba"

_PAGE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:dc="http://purl.org/dc/terms/">
  <title>Filtered Entries</title>
  <updated>2026-10-17T08:38:10Z</updated>
  <totalResults>3</totalResults>
  <startIndex>0</startIndex>
  <itemsPerPage>1</itemsPerPage>
  <entry>
    <id>urn:uuid:1f8cf2fe-e076-e018-2e09-004387350cba</id>
    <title>WikiMed Medical Encyclopedia</title>
    <updated>2026-10-10T00:00:00Z</updated>
    <summary>The largest medical encyclopedia, from Wikipedia</summary>
    <language>eng</language>
    <name>wikipedia_en_medicine</name>
    <flavour>nopic</flavour>
    <category>wikipedia</category>
    <tags>medical;wikipedia;_category:wikipedia;_pictures:no;_videos:no;_details:yes;_ftindex:yes</tags>
    <articleCount>371615</articleCount>
    <mediaCount>5493</mediaCount>
    <link rel="http://opds-spec.org/image/thumbnail"
          href="/catalog/v2/illustration/1f8cf2fe-e076-e018-2e09-004387350cba/?size=48"
          type="image/png;width=48;height=48;scale=1"/>
    <author><name>Wikipedia</name></author>
    <dc:issued>2026-10-10T00:00:00Z</dc:issued>
    <link rel="http://opds-spec.org/acquisition/open-access" type="application/x-zim"
          href="https://lb.download.kiwix.org/zim/wikipedia/wikipedia_en_medicine_nopic_2026-10.zim.meta4"
          length="1047708672" />
  </entry>
</feed>"""

_LANGS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:dc="http://purl.org/dc/terms/"
      xmlns:thr="http://purl.org/syndication/thread/1.0">
  <title>List of languages</title>
  <entry><title>Afrikaans</title><dc:language>afr</dc:language><thr:count>11</thr:count></entry>
  <entry><title>English</title><dc:language>eng</dc:language><thr:count>1312</thr:count></entry>
  <entry><title>français</title><dc:language>fra</dc:language><thr:count>517</thr:count></entry>
</feed>"""

_CATS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>List of categories</title>
  <entry><title>wikipedia</title></entry>
  <entry><title>iFixit</title></entry>
  <entry><title>gutenberg</title></entry>
</feed>"""


class _Resp:
    def __init__(self, status: int, text: str = "", content: bytes = b"", kind: str = ""):
        self.status_code = status
        self.text = text
        self.content = content or text.encode()
        self.headers = {"content-type": kind}


def _client(routes: dict[str, _Resp], calls: list | None = None) -> KiwixClient:
    calls = calls if calls is not None else []

    class _Http:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, params=None, headers=None):
            calls.append((url, params))
            for suffix, resp in routes.items():
                if url.endswith(suffix):
                    return resp
            return _Resp(404)

    return KiwixClient(lambda **kw: _Http(), "https://library.example")


# ─── the client ──────────────────────────────────────────────────────────


async def test_a_catalog_page_carries_its_total_and_what_each_book_is():
    calls: list = []
    client = _client({"/catalog/v2/entries": _Resp(200, _PAGE_XML)}, calls)
    entries, total = await client.catalog_page(
        lang="eng", query="med", category="wikipedia", tag="medical",
        maxsize=2**30, count=30, start=60,
    )
    assert total == 3
    (book,) = entries
    assert book.uuid == UUID and book.name == "wikipedia_en_medicine"
    assert book.flavour == "nopic" and book.updated.startswith("2026-10-10")
    assert book.has_pictures is False and book.has_fts is True
    assert book.size_bytes == 1047708672
    assert book.illustration_path.startswith("/catalog/v2/illustration/")
    assert calls[0][1] == {
        "count": "30", "start": "60", "lang": "eng", "q": "med",
        "category": "wikipedia", "tag": "medical", "maxsize": str(2**30),
    }


async def test_languages_and_categories_feeds():
    client = _client({"/catalog/v2/languages": _Resp(200, _LANGS_XML),
                      "/catalog/v2/categories": _Resp(200, _CATS_XML)})
    langs = await client.languages()
    assert CatalogLanguage(code="eng", name="English", count=1312) in langs
    assert await client.categories() == ["wikipedia", "iFixit", "gutenberg"]
    assert await _client({}).languages() is None


async def test_a_book_icon_is_bytes_and_a_type():
    client = _client({f"/catalog/v2/illustration/{UUID}/": _Resp(200, content=PNG, kind="image/png")})
    assert await client.illustration(UUID) == (PNG, "image/png")


# ─── browse: the paging contract ─────────────────────────────────────────


def _book(i: int, size: int) -> CatalogEntry:
    return CatalogEntry(uuid=f"u{i}", name=f"book_{i}", title=f"Book {i}", description="",
                        language="eng", category="", size_bytes=size,
                        download_url=f"https://lb.download.kiwix.org/zim/b{i}.zim.meta4")


class _Library:
    """catalog_page over a fixed list, honouring maxsize like the library."""

    def __init__(self, books: list[CatalogEntry], *, fail_from: int | None = None):
        self.books = books
        self.fail_from = fail_from
        self.asked: list[dict[str, Any]] = []
        self.base_url = "https://library.example"

    async def catalog_page(self, **kw):
        self.asked.append(kw)
        if self.fail_from is not None and len(self.asked) > self.fail_from:
            return None
        pool = [b for b in self.books
                if kw.get("maxsize") is None or b.size_bytes <= kw["maxsize"]]
        start, count = kw["start"], kw["count"]
        return pool[start:start + count], len(pool)


async def test_browse_pages_with_the_catalogs_own_offset():
    lib = _Library([_book(i, 10) for i in range(7)])
    page = await catalog.browse(lib, limit=3)
    assert [b["name"] for b in page["items"]] == ["book_0", "book_1", "book_2"]
    assert page["total"] == 7 and page["has_more"] and page["next_cursor"] == "3"
    page = await catalog.browse(lib, limit=3, cursor="6")
    assert [b["name"] for b in page["items"]] == ["book_6"]
    assert page["has_more"] is False and page["next_cursor"] is None


async def test_under_1_gb_is_the_catalogs_own_filter():
    lib = _Library([_book(0, 3 * catalog.GIB), _book(1, 10), _book(2, 20)])
    page = await catalog.browse(lib, size="small", limit=5)
    assert [b["name"] for b in page["items"]] == ["book_1", "book_2"]
    assert lib.asked[0]["maxsize"] == catalog.GIB and page["total"] == 2


async def test_1_to_10_gb_reads_on_until_the_page_is_full():
    books = [_book(i, 10) for i in range(150)] + [_book(150 + i, 2 * catalog.GIB) for i in range(5)]
    lib = _Library(books)
    page = await catalog.browse(lib, size="medium", limit=3)
    assert [b["name"] for b in page["items"]] == ["book_150", "book_151", "book_152"]
    assert lib.asked[0]["maxsize"] == 10 * catalog.GIB
    assert len(lib.asked) == 2                     # 100 small ones, then the band
    assert page["total"] is None                   # not the catalog's count any more
    assert page["next_cursor"] == "153" and page["has_more"]
    page = await catalog.browse(lib, size="medium", limit=3, cursor="153")
    assert [b["name"] for b in page["items"]] == ["book_153", "book_154"]
    assert page["has_more"] is False


async def test_a_page_that_stops_answering_part_way_keeps_its_place():
    books = [_book(i, 10) for i in range(250)]
    lib = _Library(books, fail_from=1)
    page = await catalog.browse(lib, size="medium", limit=3)
    assert page["items"] == [] and page["next_cursor"] == "100" and page["has_more"]
    assert await catalog.browse(_Library(books, fail_from=0), limit=3) is None


@pytest.mark.parametrize("bad", [
    {"lang": "en;drop"}, {"category": "a b"}, {"tag": "x" * 70},
    {"size": "huge"}, {"cursor": "ten"},
])
async def test_filters_the_catalog_must_not_be_handed(bad):
    with pytest.raises(catalog.BadFilter):
        await catalog.browse(_Library([]), **bad)


async def test_facets_sort_languages_by_books_and_are_cached():
    calls: list = []
    client = _client({"/catalog/v2/languages": _Resp(200, _LANGS_XML),
                      "/catalog/v2/categories": _Resp(200, _CATS_XML)}, calls)
    client.base_url = "https://facets.example"
    catalog._FACETS.pop(client.base_url, None)
    got = await catalog.facets(client)
    assert [x["code"] for x in got["languages"]] == ["eng", "fra", "afr"]
    assert got["categories"] == ["gutenberg", "iFixit", "wikipedia"]
    n = len(calls)
    assert await catalog.facets(client) == got and len(calls) == n


# ─── icons ───────────────────────────────────────────────────────────────


class _Icons:
    base_url = "https://icons.example"

    def __init__(self, data: bytes, kind: str = "image/png"):
        self.data, self.kind, self.asked = data, kind, 0

    async def illustration(self, uuid):
        self.asked += 1
        return self.data, self.kind


async def test_an_icon_is_a_raster_image_and_is_cached():
    catalog._ICONS.clear()
    lib = _Icons(PNG)
    got = await catalog.illustration(lib, UUID)
    assert got["type"] == "image/png" and base64.b64decode(got["data"]) == PNG
    await catalog.illustration(lib, UUID)
    assert lib.asked == 1


@pytest.mark.parametrize("data", [
    b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>",
    b"<html>not an image</html>",
    PNG + b"\0" * (catalog.ICON_MAX_BYTES + 1),
], ids=["svg", "html", "too-big"])
async def test_anything_but_a_small_raster_image_is_no_icon(data):
    catalog._ICONS.clear()
    assert await catalog.illustration(_Icons(data, "image/svg+xml"), UUID) is None


async def test_an_icon_id_is_a_uuid():
    with pytest.raises(catalog.BadFilter):
        await catalog.illustration(_Icons(PNG), "../../etc/passwd")


# ─── the core routes ─────────────────────────────────────────────────────


@pytest.fixture
def core_client(stub_sdk, monkeypatch):
    lib = _Library([_book(i, 10) for i in range(5)])
    lib.languages = None

    class _Remote:
        base_url = "https://library.example"

        def __init__(self, *a, **k):
            pass

        catalog_page = staticmethod(lib.catalog_page)

        async def illustration(self, uuid, size=48):
            return (PNG, "image/png") if uuid == UUID else None

    monkeypatch.setattr(catalog, "KiwixClient", _Remote)
    catalog._ICONS.clear()
    app = FastAPI()
    app.include_router(core_mod._build_core_router(stub_sdk), prefix="/v1/plugins/kiwix")
    return stub_sdk, lib, TestClient(app)


def test_core_catalog_page_and_its_refusals(core_client):
    sdk, lib, client = core_client
    body = client.get("/v1/plugins/kiwix/remote-catalog?limit=2&lang=eng&tag=medical").json()
    assert [b["name"] for b in body["items"]] == ["book_0", "book_1"]
    assert body["next_cursor"] == "2" and body["unavailable"] is None
    assert lib.asked[-1]["tag"] == "medical" and lib.asked[-1]["lang"] == "eng"

    assert client.get("/v1/plugins/kiwix/remote-catalog?lang=x;y").status_code == 400

    sdk.connectivity = SimpleNamespace(online=False, reason="turned_off")
    body = client.get("/v1/plugins/kiwix/remote-catalog").json()
    assert body["items"] == [] and body["unavailable"] == "internet_off"


def test_core_icon_route(core_client):
    _, _, client = core_client
    got = client.get(f"/v1/plugins/kiwix/remote-catalog/illustration/{UUID}").json()
    assert base64.b64decode(got["data"]) == PNG
    other = "00000000-0000-0000-0000-000000000000"
    assert client.get(f"/v1/plugins/kiwix/remote-catalog/illustration/{other}").status_code == 404


def test_core_state_names_the_households_search_language(stub_sdk, monkeypatch):
    async def row(sdk):
        return None

    monkeypatch.setattr(core_mod.server, "read_row", row)
    stub_sdk.config = stub_sdk.config.model_copy(update={"search_langs": " fra,eng"})
    app = FastAPI()
    app.include_router(core_mod._build_core_router(stub_sdk), prefix="/v1/plugins/kiwix")
    assert TestClient(app).get("/v1/plugins/kiwix/state").json()["search_lang"] == "fra"


# ─── the dashboard hop ───────────────────────────────────────────────────


class _Core:
    def __init__(self) -> None:
        self.answer: Any = {"type": "image/png", "data": base64.b64encode(PNG).decode()}
        self.raise_: Exception | None = None

    async def get(self, path, *, params=None):
        if self.raise_ is not None:
            raise self.raise_
        return self.answer


class _Ctx:
    def __init__(self) -> None:
        self.slug = "kiwix"
        self.core = _Core()
        self.routers: list = []

    async def db_session_scope(self):  # pragma: no cover
        raise AssertionError("no DB here")

    def add_router(self, router) -> None:
        self.routers.append(router)


@pytest.fixture
def dash():
    ctx = _Ctx()
    web_mod.register_web(ctx)
    app = FastAPI()
    app.include_router(ctx.routers[0], prefix="/api/plugins/kiwix")
    return ctx, TestClient(app)


def test_the_dashboard_serves_an_icon_as_an_image(dash):
    ctx, client = dash
    resp = client.get(f"/api/plugins/kiwix/illustration/{UUID}")
    assert resp.status_code == 200 and resp.content == PNG
    assert resp.headers["content-type"] == "image/png"
    assert "max-age" in resp.headers["cache-control"]
    assert resp.headers["x-content-type-options"] == "nosniff"


@pytest.mark.parametrize("answer", [
    {"type": "image/svg+xml", "data": base64.b64encode(b"<svg/>").decode()},
    {"type": "text/html", "data": base64.b64encode(b"<b>x</b>").decode()},
    {"type": "image/png", "data": "not base64!"},
])
def test_the_dashboard_serves_nothing_but_a_raster_icon(dash, answer):
    ctx, client = dash
    ctx.core.answer = answer
    assert client.get(f"/api/plugins/kiwix/illustration/{UUID}").status_code == 404


def test_the_dashboard_hop_when_the_core_is_down_or_refuses(dash):
    ctx, client = dash
    ctx.core.raise_ = RuntimeError("core service unreachable")
    assert client.get(f"/api/plugins/kiwix/illustration/{UUID}").status_code == 404
    assert client.get("/api/plugins/kiwix/remote-catalog").json()["unavailable"] == "core_offline"
    assert client.get("/api/plugins/kiwix/catalog-facets").json()["unavailable"] == "core_offline"

    ctx.core.raise_ = HTTPException(status_code=400, detail="unusable filter value")
    resp = client.get("/api/plugins/kiwix/remote-catalog?lang=eng")
    assert resp.status_code == 400
    assert client.get("/api/plugins/kiwix/illustration/not-a-uuid").status_code == 400
