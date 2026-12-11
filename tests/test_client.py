"""KiwixClient parsing tests against canned server payloads (the real
server's shapes are pinned by the opt-in integration smoke)."""

from __future__ import annotations

from typing import Any

from domovoi_plugin_kiwix.client import KiwixClient

_SEARCH_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
  <title>Search: sourdough</title>
  <item>
    <title>Sourdough</title>
    <link>/viewer#wikipedia_en_simple/A/Sourdough</link>
    <description>...naturally leavened <b>sourdough</b> bread...</description>
  </item>
  <item>
    <title>Bread</title>
    <link>/content/wikipedia_en_simple/A/Bread?bookName=x</link>
    <description>flour and water</description>
  </item>
  <item><title>junk without a link</title><link>#</link></item>
</channel></rss>"""

_CATALOG_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"
      xmlns:opensearch="http://a9.com/-/spec/opensearch/1.1/">
  <opensearch:totalResults>2</opensearch:totalResults>
  <entry>
    <id>urn:uuid:aaa-bbb</id>
    <title>Simple English Wikipedia</title>
    <name>wikipedia_en_simple</name>
    <summary>The free encyclopedia, simplified</summary>
    <language>eng</language>
    <category>wikipedia</category>
    <tags>wikipedia;_ftindex:yes;_pictures:no</tags>
    <articleCount>250000</articleCount>
    <mediaCount>3</mediaCount>
    <link rel="http://opds-spec.org/acquisition/open-access"
          type="application/x-zim"
          href="https://mirror.example/wikipedia_en_simple.zim" length="300000000"/>
    <link type="image/png" href="/catalog/v2/illustration/aaa-bbb/?size=48"/>
  </entry>
  <entry>
    <id>urn:uuid:ccc-ddd</id>
    <title>No-index book</title>
    <name>noindex_book</name>
    <summary>no fts here</summary>
    <language>eng</language>
    <category>other</category>
    <tags>other;_ftindex:no</tags>
    <articleCount>10</articleCount>
    <mediaCount>0</mediaCount>
  </entry>
</feed>"""


class _FakeResponse:
    def __init__(self, status_code: int, body: str = "", payload: Any = None):
        self.status_code = status_code
        self.text = body
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class _FakeClient:
    def __init__(self, routes: dict[str, _FakeResponse], calls: list):
        self._routes = routes
        self._calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url: str, params=None, headers=None):
        self._calls.append((url, params))
        for prefix, resp in self._routes.items():
            if url.split("?")[0].endswith(prefix.split("?")[0]) or prefix in url:
                return resp
        return _FakeResponse(404)


def make_client(routes: dict[str, _FakeResponse], calls: list | None = None):
    calls = calls if calls is not None else []
    def factory(**kwargs):
        return _FakeClient(routes, calls)
    return KiwixClient(factory, "http://127.0.0.1:9467"), calls


async def test_search_parses_hits_and_link_shapes():
    client, calls = make_client({"/search": _FakeResponse(200, _SEARCH_XML)})
    hits = await client.search("sourdough", book_ids=["uuid-aaa"])
    assert [h.title for h in hits] == ["Sourdough", "Bread"]
    # Both /viewer# and /content/ link shapes resolve to (book, path).
    assert hits[0].book == "wikipedia_en_simple"
    assert hits[0].path == "A/Sourdough"
    assert hits[1].path == "A/Bread"
    assert "sourdough" in hits[0].snippet          # tags stripped
    # Repeated books.id keys ride as pairs (UUIDs — see client).
    url, params = calls[0]
    assert ("books.id", "uuid-aaa") in params


async def test_search_multi_book_params():
    client, calls = make_client({"/search": _FakeResponse(200, _SEARCH_XML)})
    await client.search("x", book_ids=["a", "b"], page_length=5)
    _, params = calls[0]
    assert params.count(("books.id", "a")) == 1
    assert params.count(("books.id", "b")) == 1
    assert ("pageLength", "5") in params


async def test_search_unreachable_is_none_empty_is_empty():
    client, _ = make_client({})
    assert await client.search("x", book_ids=["a"]) is None

    empty = "<rss><channel><title>none</title></channel></rss>"
    client, _ = make_client({"/search": _FakeResponse(200, empty)})
    assert await client.search("x", book_ids=["a"]) == []


async def test_catalog_entries_and_fts_flag():
    client, _ = make_client(
        {"/catalog/v2/entries": _FakeResponse(200, _CATALOG_XML)}
    )
    entries = await client.catalog_entries()
    assert len(entries) == 2
    wiki = entries[0]
    assert wiki.name == "wikipedia_en_simple"
    assert wiki.uuid == "aaa-bbb"
    assert wiki.language == "eng"
    assert wiki.size_bytes == 300000000
    assert wiki.article_count == 250000
    assert wiki.download_url.endswith(".zim")
    assert "illustration" in wiki.illustration_path
    assert wiki.has_fts is True
    assert entries[1].has_fts is False


async def test_total_books_probe():
    client, _ = make_client(
        {"/catalog/v2/entries": _FakeResponse(200, _CATALOG_XML)}
    )
    assert await client.total_books() == 2

    client, _ = make_client({})
    assert await client.total_books() is None


async def test_suggest_is_soft():
    client, _ = make_client(
        {"/suggest": _FakeResponse(200, payload=[
            {"value": "Sourdough", "label": "Sourdough", "path": "A/Sourdough"},
            {"value": "run full text search"},          # no path — dropped
        ])}
    )
    got = await client.suggest("wikipedia_en_simple", "sourd")
    assert len(got) == 1 and got[0]["path"] == "A/Sourdough"

    client, _ = make_client({"/suggest": _FakeResponse(200, body="not json")})
    assert await client.suggest("b", "t") == []
