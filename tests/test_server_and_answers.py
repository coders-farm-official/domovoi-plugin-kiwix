"""server.py + answers.py on the live tier (requires_db): row lifecycle,
catalog sync, search-target curation, the lookup pipeline (fake kiwix
client), and the progressive summary task (fake Ollama, recorded
announce)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import text

from domovoi_plugin_kiwix import answers, provision, server
from domovoi_plugin_kiwix.client import CatalogEntry, SearchHit

from tests.conftest import make_settings, requires_db

pytestmark = requires_db

_WIKI = CatalogEntry(
    uuid="aaa", name="wikipedia_en_simple", title="Simple Wikipedia",
    description="the free encyclopedia", language="eng",
    category="wikipedia", tags=("wikipedia", "_ftindex:yes"),
    size_bytes=300_000_000, article_count=250000, media_count=0,
)
_NOFTS = CatalogEntry(
    uuid="bbb", name="noindex", title="No Index", description="",
    language="eng", category="other", tags=("_ftindex:no",),
    size_bytes=10, article_count=1, media_count=0,
)
_FRENCH = CatalogEntry(
    uuid="ccc", name="wikipedia_fr", title="Wikipédia", description="",
    language="fra", category="wikipedia", tags=("_ftindex:yes",),
    size_bytes=400_000_000, article_count=1, media_count=0,
)


class _FakeKiwix:
    """Programmable KiwixClient double."""

    books: int | None = 3
    entries: list[CatalogEntry] = [_WIKI, _NOFTS, _FRENCH]
    hits: list[SearchHit] | None = []
    html: str | None = "<p>Sourdough is bread. It ferments. Long history.</p>"

    def __init__(self, *a: Any, **k: Any) -> None:
        pass

    async def total_books(self):
        return type(self).books

    async def catalog_entries(self, **kwargs):
        return type(self).entries

    async def search(self, pattern, *, book_ids, page_length=10):
        return type(self).hits

    async def suggest(self, book, term, count=5):
        return []

    async def raw_content(self, book, path):
        return type(self).html


@pytest.fixture
def fake_kiwix(monkeypatch, live_sdk):
    monkeypatch.setattr(
        server, "local_client",
        lambda sdk: _FakeKiwix(),
    )
    _FakeKiwix.books = 3
    _FakeKiwix.entries = [_WIKI, _NOFTS, _FRENCH]
    _FakeKiwix.hits = []
    return _FakeKiwix


async def test_probe_online_syncs_catalog_and_notifies(live_sdk, fake_kiwix, monkeypatch):
    await server.ensure_row(live_sdk)
    monkeypatch.setattr(provision, "docker_available", lambda: True)

    async def running(name):
        return ("running", datetime.now(timezone.utc) - timedelta(hours=1))

    monkeypatch.setattr(provision, "container_state", running)

    row = await server.probe_and_update(live_sdk)
    assert row["status"] == "online"
    assert row["book_count"] == 3
    assert ("server_changed", "status_online") in live_sdk.realtime.notified
    assert ("server_changed", "zims_synced") in live_sdk.realtime.notified

    # Curated search targets: FTS-capable + language-filtered, size order.
    assert await server.search_plan(live_sdk) == [["aaa"]]

    live_sdk.config = make_settings(
        zim_dir=live_sdk.config.zim_dir, search_langs="eng,fra"
    )
    # Different languages are never in one /search (kiwix refuses): one
    # call per language, the group with the biggest book first.
    assert await server.search_plan(live_sdk) == [["ccc"], ["aaa"]]


async def test_sync_catalog_removes_gone_books(live_sdk, fake_kiwix):
    await server.ensure_row(live_sdk)
    await server.sync_catalog(live_sdk)
    fake_kiwix.entries = [_WIKI]
    await server.sync_catalog(live_sdk)
    async with live_sdk.db.session_scope() as s:
        rows = (await s.execute(text("SELECT name FROM kiwix_zims"))).all()
    assert [r[0] for r in rows] == ["wikipedia_en_simple"]


async def test_reap_lookups_retention(live_sdk):
    await server.ensure_row(live_sdk)
    async with live_sdk.db.session_scope() as s:
        await s.execute(
            text(
                "INSERT INTO kiwix_lookups (question, created_at) VALUES "
                "('old', NOW() - interval '400 days'), ('new', NOW())"
            )
        )
    await server.reap_lookups(live_sdk)
    async with live_sdk.db.session_scope() as s:
        rows = (await s.execute(text("SELECT question FROM kiwix_lookups"))).all()
    assert [r[0] for r in rows] == ["new"]


# ─── the lookup pipeline ─────────────────────────────────────────────────

async def test_perform_no_archives(live_sdk, fake_kiwix):
    await server.ensure_row(live_sdk)
    result = await answers.perform(live_sdk, "x", room_id=None, origin="voice")
    assert isinstance(result, str) and "no searchable archives" in result


async def test_perform_no_results_records_lookup(live_sdk, fake_kiwix):
    await server.ensure_row(live_sdk)
    await server.sync_catalog(live_sdk)
    fake_kiwix.hits = []
    result = await answers.perform(live_sdk, "the void", room_id="office",
                                   origin="voice")
    assert isinstance(result, str) and "doesn't seem to cover" in result
    async with live_sdk.db.session_scope() as s:
        row = (
            await s.execute(
                text("SELECT status FROM kiwix_lookups WHERE question = 'the void'")
            )
        ).first()
    assert row[0] == "no_results"


async def test_perform_happy_path_and_summary_announce(live_sdk, fake_kiwix, monkeypatch):
    await server.ensure_row(live_sdk)
    await server.sync_catalog(live_sdk)
    fake_kiwix.hits = [
        SearchHit(title="Sourdough", book="wikipedia_en_simple",
                  path="A/Sourdough", snippet="bread"),
    ]
    result = await answers.perform(live_sdk, "sourdough", room_id="office",
                                   origin="voice")
    assert isinstance(result, answers.Lookup)
    assert result.lead_text.startswith("Sourdough is bread")

    async def fake_summarize(sdk, lookup):
        return "It's naturally fermented bread with a tangy taste."

    monkeypatch.setattr(answers, "summarize", fake_summarize)
    answers.summarize_soon(live_sdk, result, "office")
    for _ in range(200):  # let the task land
        if live_sdk.speech.calls:
            break
        await asyncio.sleep(0.01)

    (call,) = live_sdk.speech.calls
    assert call["room_id"] == "office"
    assert call["text"].startswith("About Sourdough — what I've summarized")
    async with live_sdk.db.session_scope() as s:
        row = (
            await s.execute(
                text("SELECT status, summary FROM kiwix_lookups WHERE id = :id"),
                {"id": result.lookup_id},
            )
        ).first()
    assert row[0] == "done" and "fermented" in row[1]


async def test_summary_failure_lands_on_row_no_announce(live_sdk, fake_kiwix, monkeypatch):
    await server.ensure_row(live_sdk)
    await server.sync_catalog(live_sdk)
    fake_kiwix.hits = [
        SearchHit(title="Sourdough", book="wikipedia_en_simple",
                  path="A/Sourdough", snippet=""),
    ]
    result = await answers.perform(live_sdk, "sourdough", room_id="office",
                                   origin="voice")

    async def broken(sdk, lookup):
        return None

    monkeypatch.setattr(answers, "summarize", broken)
    answers.summarize_soon(live_sdk, result, "office")
    await asyncio.sleep(0.05)

    assert live_sdk.speech.calls == []
    async with live_sdk.db.session_scope() as s:
        row = (
            await s.execute(
                text("SELECT status, decision_reason, summary_model "
                     "FROM kiwix_lookups WHERE id = :id"),
                {"id": result.lookup_id},
            )
        ).first()
    # 1.3.0: the extract was the answer; the row says the summary failed.
    assert row[0] == "extract_only"
    assert "the summary failed" in row[1]
    assert row[2] == "llama3.2:3b"


async def test_perform_with_ai_off_records_extract_only(live_sdk, fake_kiwix):
    # AI features off: the row says "extract only" (as with the Spoken
    # summaries toggle off), never "summarizing" and then "failed".
    from types import SimpleNamespace

    live_sdk.core_config = SimpleNamespace(ai_features=False)
    await server.ensure_row(live_sdk)
    await server.sync_catalog(live_sdk)
    fake_kiwix.hits = [
        SearchHit(title="Sourdough", book="wikipedia_en_simple",
                  path="A/Sourdough", snippet=""),
    ]
    result = await answers.perform(live_sdk, "sourdough", room_id="office",
                                   origin="voice")
    assert isinstance(result, answers.Lookup)
    async with live_sdk.db.session_scope() as s:
        row = (
            await s.execute(
                text("SELECT status FROM kiwix_lookups WHERE id = :id"),
                {"id": result.lookup_id},
            )
        ).first()
    assert row[0] == "extract_only"


# ─── the shelf is read again until it matches the server (Testing, 1.4.5:
#     kiwix_zims stayed empty while the server reported one book) ──────────


class _Counting(_FakeKiwix):
    reads = 0
    fail_reads = 0

    async def catalog_entries(self, **kwargs):
        type(self).reads += 1
        if type(self).fail_reads:
            type(self).fail_reads -= 1
            return None
        return type(self).entries


@pytest.fixture
def shelf(monkeypatch, live_sdk):
    monkeypatch.setattr(server, "_SYNCED", {})
    monkeypatch.setattr(server, "local_client", lambda sdk: _Counting())
    _Counting.books, _Counting.entries = 1, [_WIKI]
    _Counting.reads, _Counting.fail_reads = 0, 0
    started = {"at": datetime.now(timezone.utc) - timedelta(hours=1)}
    monkeypatch.setattr(provision, "docker_available", lambda: True)

    async def running(name):
        return ("running", started["at"])

    monkeypatch.setattr(provision, "container_state", running)
    return started


async def _shelf_names(live_sdk) -> list[str]:
    async with live_sdk.db.session_scope() as s:
        rows = await s.execute(text("SELECT name FROM plugin_kiwix.kiwix_zims ORDER BY name"))
        return [r[0] for r in rows.all()]


async def test_a_failed_read_is_tried_again_with_the_count_unchanged(live_sdk, shelf):
    await server.ensure_row(live_sdk)
    _Counting.fail_reads = 1
    await server.probe_and_update(live_sdk)
    assert await _shelf_names(live_sdk) == []                 # the read failed
    row = await server.probe_and_update(live_sdk)             # same count: 1
    assert row["book_count"] == 1
    assert await _shelf_names(live_sdk) == ["wikipedia_en_simple"]


async def test_an_empty_shelf_with_books_on_the_server_is_read_again(live_sdk, shelf):
    await server.ensure_row(live_sdk)
    _Counting.entries = []                                    # catalog not ready yet
    await server.probe_and_update(live_sdk)
    _Counting.entries = [_WIKI]
    await server.probe_and_update(live_sdk)
    assert await _shelf_names(live_sdk) == ["wikipedia_en_simple"]


async def test_another_port_is_another_server(live_sdk, shelf):
    await server.ensure_row(live_sdk)
    await server.probe_and_update(live_sdk)
    assert await _shelf_names(live_sdk) == ["wikipedia_en_simple"]
    live_sdk.config = make_settings(zim_dir=live_sdk.config.zim_dir, http_port=9468)
    _Counting.entries = [_FRENCH]                             # same count, other book
    await server.probe_and_update(live_sdk)
    assert await _shelf_names(live_sdk) == ["wikipedia_fr"]


async def test_a_recreated_container_is_another_server(live_sdk, shelf):
    await server.ensure_row(live_sdk)
    await server.probe_and_update(live_sdk)
    shelf["at"] = datetime.now(timezone.utc)                  # recreated just now
    _Counting.entries = [_FRENCH]
    await server.probe_and_update(live_sdk)
    assert await _shelf_names(live_sdk) == ["wikipedia_fr"]


async def test_a_steady_server_is_not_read_on_every_probe(live_sdk, shelf):
    await server.ensure_row(live_sdk)
    for _ in range(3):
        await server.probe_and_update(live_sdk)
    assert _Counting.reads == 1
