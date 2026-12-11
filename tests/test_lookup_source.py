"""The offline library as a lookup source (1.2.6, Domovoi SDK 1.8).

No database and no Kiwix server: ``server.local_client`` and
``server.search_plan`` are faked. What is pinned: the source keeps the
SDK's contract (validated by the core's own check) and is registered as
LOCAL by the core (this plugin's slug is allowlisted), its hits name the
article and its licence, ``fetch`` returns the article's text, a Kiwix
server that isn't on this network is never asked, and an older core
(no ``add_lookup_source``) loads the plugin as before.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from domovoi_plugin_kiwix import lookup_source, server
from domovoi_plugin_kiwix.client import SearchHit

ARTICLE = ("<h1>Red panda</h1><p>The red panda is a small mammal. It eats bamboo.</p>"
           "<h2>Habitat</h2><p>It lives in forests of the eastern Himalayas.</p>")


class _Client:
    def __init__(self, base="http://127.0.0.1:9467") -> None:
        self.base_url = base
        self.asked: list[str] = []

    async def search(self, pattern, *, book_ids, page_length=10):
        self.asked.append(pattern)
        return [SearchHit(title="Red panda", book="wikipedia_en_all", path="A/Red_panda",
                          snippet="The red panda is a small mammal."),
                SearchHit(title="Ifixit panda", book="ifixit_en", path="A/P", snippet="x")]

    async def raw_content(self, book, path):
        return ARTICLE


@pytest.fixture
def client(monkeypatch):
    c = _Client()
    monkeypatch.setattr(server, "local_client", lambda sdk: c)

    async def _plan(sdk):
        return [["uuid-1"]]

    monkeypatch.setattr(server, "search_plan", _plan)
    return c


def _run(coro):
    return asyncio.run(coro)


def test_the_source_keeps_the_sdk_contract_and_is_local() -> None:
    from domovoi import lookup
    from domovoi.capabilities import CapabilityRegistry

    src = lookup_source.KiwixLookupSource(SimpleNamespace())
    assert lookup.validate_source(src) == "local"
    reg = CapabilityRegistry()
    registered = lookup.register(src, slug="kiwix", registry=reg)
    assert registered.lookup_class == "local" and not lookup.needs_permission(registered)


def test_search_returns_the_articles_with_their_licence(client) -> None:
    hits = _run(lookup_source.KiwixLookupSource(SimpleNamespace()).search("red panda", limit=3))
    assert [h.id for h in hits] == ["wikipedia_en_all/A/Red_panda", "ifixit_en/A/P"]
    assert hits[0].licence == "CC BY-SA 4.0" and hits[1].licence is None
    assert hits[0].url is None and hits[0].section == "wikipedia_en_all"
    assert client.asked == ["red panda"]


def test_fetch_returns_the_article_text_by_section(client) -> None:
    doc = _run(lookup_source.KiwixLookupSource(SimpleNamespace()).fetch("wikipedia_en_all/A/Red_panda"))
    assert "eats bamboo" in doc.text and "Habitat: It lives in forests" in doc.text
    assert doc.licence == "CC BY-SA 4.0"
    assert _run(lookup_source.KiwixLookupSource(SimpleNamespace()).fetch("no-slash")) is None


def test_a_kiwix_server_on_the_internet_is_never_asked(monkeypatch) -> None:
    far = _Client(base="https://library.example.org")
    monkeypatch.setattr(server, "local_client", lambda sdk: far)
    src = lookup_source.KiwixLookupSource(SimpleNamespace())
    assert _run(src.search("red panda")) == [] and far.asked == []
    assert _run(src.fetch("wikipedia_en_all/A/Red_panda")) is None
    # One on this network is.
    lan = _Client(base="http://192.168.1.20:9467")
    monkeypatch.setattr(server, "local_client", lambda sdk: lan)

    async def _plan(sdk):
        return [["u"]]

    monkeypatch.setattr(server, "search_plan", _plan)
    assert _run(src.search("red panda")) and lan.asked == ["red panda"]


def test_a_refused_language_group_does_not_hide_a_good_one(monkeypatch) -> None:
    from domovoi_plugin_kiwix.client import SearchRefused

    class _Two(_Client):
        async def search(self, pattern, *, book_ids, page_length=10):
            self.asked.append(tuple(book_ids))
            if book_ids == ["bad"]:
                raise SearchRefused(400, "mixed")
            return await super().search(pattern, book_ids=book_ids, page_length=page_length)

    c = _Two()
    monkeypatch.setattr(server, "local_client", lambda sdk: c)

    async def _plan(sdk):
        return [["bad"], ["good"]]

    monkeypatch.setattr(server, "search_plan", _plan)
    hits = _run(lookup_source.KiwixLookupSource(SimpleNamespace()).search("red panda"))
    assert hits and [a for a in c.asked if isinstance(a, tuple)] == [("bad",), ("good",)]


def test_no_library_or_no_archives_finds_nothing(monkeypatch) -> None:
    monkeypatch.setattr(server, "local_client", lambda sdk: None)
    assert _run(lookup_source.KiwixLookupSource(SimpleNamespace()).search("x")) == []


def test_an_older_core_loads_without_it() -> None:
    class OldCtx:
        pass

    assert lookup_source.register(OldCtx(), SimpleNamespace()) is False

    class NewCtx:
        def __init__(self) -> None:
            self.sources = []

        def add_lookup_source(self, src):
            self.sources.append(src)

    ctx = NewCtx()
    assert lookup_source.register(ctx, SimpleNamespace()) is True
    assert isinstance(ctx.sources[0], lookup_source.KiwixLookupSource)


# ─── Relevance score (1.3.1): kiwix-serve ranks nothing, so we do ───────


def test_an_unrelated_question_scores_low() -> None:
    # The owner's report: full-text search returned this for "Lansing restaurants".
    junk = lookup_source.relevance(
        "Lansing restaurants", "COVID-19 pandemic in Michigan",
        "The first cases in Michigan were reported in Detroit and Lansing.")
    good = lookup_source.relevance(
        "Lansing restaurants", "Lansing, Michigan",
        "Restaurants in downtown Lansing include")
    assert junk < 0.3 < 0.6 < good
    assert lookup_source.relevance("Lansing restaurants", "Bamboo", "A grass.") == 0.0


def test_question_words_and_plurals_do_not_count() -> None:
    assert lookup_source.relevance("what is the red panda", "Red panda", "") == pytest.approx(0.7)
    assert lookup_source.relevance("red pandas", "Red panda", "red panda") == 1.0
    assert lookup_source.relevance("what is the", "The", "what") == 0.0


def test_hits_carry_their_score_best_first(client) -> None:
    hits = _run(lookup_source.KiwixLookupSource(SimpleNamespace()).search("red panda", limit=3))
    assert hits[0].id == "wikipedia_en_all/A/Red_panda" and hits[0].score == 1.0
    assert hits[1].score < 0.5
    assert [h.score for h in hits] == sorted((h.score for h in hits), reverse=True)
