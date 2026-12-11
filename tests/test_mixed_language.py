"""1.1.3: a book covering several languages no longer breaks Library search.

kiwix-serve answers HTTP 400 ("Two or more books in different languages
would participate in search") when one /search mixes languages. The
owner's "TED farming" lists twelve languages, so it passed the old
substring test for ``eng`` and every search failed. No database needed:
the selection is a pure function and the lookup runs on a fake server.
"""

from __future__ import annotations

import logging

import pytest

from domovoi_plugin_kiwix import answers, server
from domovoi_plugin_kiwix.client import KiwixClient, SearchRefused

from tests.conftest import make_settings
from tests.test_client import _SEARCH_XML, _FakeResponse, make_client

_TED_LANGS = "eng,fra,ara,spa,zho,vie,ita,kor,por,tur,heb,rus"

# kiwix-serve's real refusal body (shape as seen on the owner's server).
_REFUSED_XML = """<?xml version="1.0" encoding="UTF-8"?>
<error>Invalid request</error>
<detail>Invalid request</detail>
<detail>Two or more books in different languages would participate in search, which may lead to confusing results.</detail>
"""

# What the owner's server actually sent: the XML declaration is missing
# its "?", so it is not well-formed XML.
_REFUSED_REAL = "\n".join([
    '<?xml version="1.0" encoding="UTF-8">',
    "<error>Invalid request</error>",
    '<detail>The requested URL "/search?pattern=farming" is not a valid '
    "request.</detail>",
    "<detail>Two or more books in different languages would participate in "
    "search, which may lead to confusing results.</detail>",
])

_NO_HITS = "<rss><channel><title>Search</title></channel></rss>"


# ─── which books go into which /search ───────────────────────────────────

def test_multi_language_book_is_left_out_of_full_text_search():
    rows = [("ted", _TED_LANGS), ("wiki", "eng"), ("docs", "eng")]
    assert server.plan_searches(rows, ["eng"], 8) == [["wiki", "docs"]]
    # Even with every one of its languages configured: kiwix-serve
    # refuses it as the only book of a /search too, so it is never sent.
    full = _TED_LANGS.split(",")
    assert server.plan_searches(rows, full, 8) == [["wiki", "docs"]]
    assert server.plan_searches([("ted", _TED_LANGS)], full, 8) == []


def test_two_language_book_is_not_an_english_book():
    rows = [("duo", "eng,fra"), ("wiki", "eng")]
    assert server.plan_searches(rows, ["eng", "fra"], 8) == [["wiki"]]
    assert server.plan_searches(rows, ["eng"], 8) == [["wiki"]]


def test_different_single_languages_are_separate_groups_biggest_first():
    rows = [("fr1", "fra"), ("en1", "eng"), ("fr2", "fra"), ("de1", "deu")]
    plan = server.plan_searches(rows, ["eng", "fra"], 8)
    assert plan == [["fr1", "fr2"], ["en1"]]      # deu not configured


def test_cap_applies_per_group_and_order_stays_biggest_first():
    rows = [(f"e{i}", "eng") for i in range(5)]
    assert server.plan_searches(rows, ["eng"], 3) == [["e0", "e1", "e2"]]


def test_no_language_filter_still_never_mixes():
    rows = [("a", "eng"), ("b", "fra"), ("c", "eng,fra"), ("d", "eng")]
    assert server.plan_searches(rows, [], 8) == [["a", "d"], ["b"]]


def test_book_without_a_language_is_out_when_languages_are_set():
    assert server.plan_searches([("x", ""), ("y", None)], ["eng"], 8) == []


def test_normal_single_language_library_is_one_search():
    rows = [("big", "eng"), ("small", "eng")]
    assert server.plan_searches(rows, ["eng"], 8) == [["big", "small"]]


# ─── the refused search, told apart from an unreachable server ───────────

async def test_400_is_refused_with_kiwix_reason_logged_at_warning(caplog):
    client, _ = make_client({"/search": _FakeResponse(400, _REFUSED_XML)})
    with caplog.at_level(logging.WARNING, logger="domovoi_plugin_kiwix.client"):
        with pytest.raises(SearchRefused) as exc:
            await client.search("farming", book_ids=["a", "ted"])
    assert exc.value.status == 400
    assert "different languages" in exc.value.detail
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings and "different languages" in warnings[0].getMessage()


async def test_refusal_detail_survives_the_servers_malformed_xml():
    client, _ = make_client({"/search": _FakeResponse(400, _REFUSED_REAL)})
    with pytest.raises(SearchRefused) as exc:
        await client.search("farming", book_ids=["a", "ted"])
    assert exc.value.detail.startswith("Invalid request; The requested URL")
    assert "different languages" in exc.value.detail
    assert "<" not in exc.value.detail


async def test_5xx_and_transport_failure_stay_none():
    client, _ = make_client({"/search": _FakeResponse(503, "busy")})
    assert await client.search("x", book_ids=["a"]) is None

    def boom(**kwargs):
        raise OSError("connection refused")

    unreachable = KiwixClient(boom, "http://127.0.0.1:1")
    assert await unreachable.search("x", book_ids=["a"]) is None


async def test_single_language_search_still_works():
    client, _ = make_client({"/search": _FakeResponse(200, _SEARCH_XML)})
    hits = await client.search("sourdough", book_ids=["a"])
    assert [h.title for h in hits] == ["Sourdough", "Bread"]


# ─── the lookup: honest wording, groups in turn, solo book last ──────────

class _Seq:
    """Fake httpx client: /search answers come from a queue, anything
    else (the article) is a small page."""

    def __init__(self, responses, seen):
        self._responses, self._seen = responses, seen

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, params=None, headers=None):
        if url.endswith("/search"):
            self._seen.append([v for k, v in params if k == "books.id"])
            return self._responses.pop(0)
        return _FakeResponse(200, "<p>Farming is growing food. Old.</p>")


def _wire(monkeypatch, stub_sdk, responses, plan):
    seen: list[list[str]] = []
    queue = list(responses)
    monkeypatch.setattr(
        server, "local_client",
        lambda sdk: KiwixClient(
            lambda **kw: _Seq(queue, seen), "http://127.0.0.1:9467"),
    )

    async def fake_plan(sdk):
        return plan

    async def fake_record(sdk, **kw):
        return 1

    monkeypatch.setattr(server, "search_plan", fake_plan)
    monkeypatch.setattr(answers, "_record", fake_record)
    stub_sdk.config = make_settings(
        zim_dir=stub_sdk.config.zim_dir, suggest_fallback=False)
    return seen


async def test_refused_search_is_not_blamed_on_the_server(monkeypatch, stub_sdk):
    _wire(monkeypatch, stub_sdk, [_FakeResponse(400, _REFUSED_XML)],
          [["a", "ted"]])
    msg = await answers.perform(stub_sdk, "farming", room_id=None, origin="web")
    assert msg == ("The library couldn't search those books together — the "
                   "Library tab has the details.")
    assert "isn't answering" not in msg


async def test_unreachable_server_still_says_not_answering(monkeypatch, stub_sdk):
    _wire(monkeypatch, stub_sdk, [_FakeResponse(503, "")], [["a"]])
    msg = await answers.perform(stub_sdk, "farming", room_id=None, origin="web")
    assert "isn't answering" in msg


async def test_next_language_group_is_tried_when_the_first_has_no_hits(
        monkeypatch, stub_sdk):
    seen = _wire(
        monkeypatch, stub_sdk,
        [_FakeResponse(200, _NO_HITS), _FakeResponse(200, _SEARCH_XML)],
        [["fr1", "fr2"], ["en1"]])
    result = await answers.perform(stub_sdk, "sourdough", room_id=None,
                                   origin="web")
    assert isinstance(result, answers.Lookup)
    assert seen == [["fr1", "fr2"], ["en1"]]


async def test_first_group_with_hits_ends_the_search(monkeypatch, stub_sdk):
    seen = _wire(monkeypatch, stub_sdk, [_FakeResponse(200, _SEARCH_XML)],
                 [["wiki"], ["ted"]])
    result = await answers.perform(stub_sdk, "sourdough", room_id=None,
                                   origin="web")
    assert isinstance(result, answers.Lookup)
    assert seen == [["wiki"]]


async def test_a_refused_group_does_not_hide_a_good_one(monkeypatch, stub_sdk):
    _wire(monkeypatch, stub_sdk,
          [_FakeResponse(400, _REFUSED_XML), _FakeResponse(200, _SEARCH_XML)],
          [["a", "b"], ["c"]])
    result = await answers.perform(stub_sdk, "sourdough", room_id=None,
                                   origin="web")
    assert isinstance(result, answers.Lookup)
