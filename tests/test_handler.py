"""Handler tests: fast-path anchoring, the progressive voice flow
(answers module mocked), and the chat tool surface."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from domovoi_plugin_kiwix import answers
from domovoi_plugin_kiwix.handlers.kiwix import KiwixHandler

from tests.conftest import make_settings

CTX = SimpleNamespace(session_id=None, room_id="office")


def _match(handler, phrase):
    for fp in handler.fast_paths:
        pattern, method = fp
        m = pattern.match(phrase)
        if m:
            return m, method
    return None, None


MATCHES = [
    "look up quantum entanglement",
    "look up the french revolution",
    "search the library for red pandas",
    "search library for red pandas",
    "what does the encyclopedia say about sourdough",
    "what does the library say about mars",
]

NON_MATCHES = [
    "find creep in my library",        # core library handler's
    "play the beatles",
    "what is quantum entanglement",    # QA model's territory — unclaimed
    "search for red pandas",           # too generic — media provider's
    "look it up",
]


@pytest.mark.parametrize("phrase", MATCHES)
def test_fast_paths_match(stub_sdk, phrase):
    m, _ = _match(KiwixHandler(stub_sdk), phrase)
    assert m is not None, f"expected a fast path to claim {phrase!r}"


@pytest.mark.parametrize("phrase", NON_MATCHES)
def test_fast_paths_leave_foreign_phrasings_alone(stub_sdk, phrase):
    m, _ = _match(KiwixHandler(stub_sdk), phrase)
    assert m is None, f"no fast path should claim {phrase!r}"


# ─── flows (answers module mocked) ───────────────────────────────────────

_LOOKUP = answers.Lookup(
    lookup_id=1, question="sourdough", article_title="Sourdough",
    book_name="wikipedia_en_simple", article_path="A/Sourdough",
    lead_text="Sourdough is bread made by fermenting dough.",
    html="<p>Sourdough is bread made by fermenting dough.</p>",
)


class _Recorder:
    def __init__(self, monkeypatch, result):
        self.performs: list[dict] = []
        self.extra: list[dict] = []
        self.summarize_calls: list[tuple] = []

        async def perform(sdk, question, *, room_id, origin, **kw):
            self.performs.append(
                {"question": question, "room_id": room_id, "origin": origin}
            )
            self.extra.append(kw)
            return result

        def summarize_soon(sdk, lookup, room_id):
            self.summarize_calls.append((lookup.lookup_id, room_id))

        monkeypatch.setattr(answers, "perform", perform)
        monkeypatch.setattr(answers, "summarize_soon", summarize_soon)


async def _dispatch(handler, phrase, ctx=CTX):
    m, method = _match(handler, phrase)
    assert m is not None
    return await method(handler, m, ctx, None)


async def test_progressive_voice_answer(monkeypatch, stub_sdk):
    rec = _Recorder(monkeypatch, _LOOKUP)
    resp = await _dispatch(KiwixHandler(stub_sdk), "look up sourdough")
    assert rec.performs == [
        {"question": "sourdough", "room_id": "office", "origin": "voice"}
    ]
    # The extract speaks NOW, with attribution and the follow-up promise.
    assert resp.text.startswith("Sourdough is bread")
    assert "from Sourdough, in the offline library" in resp.text
    assert "follow up with a summary" in resp.text
    # ...and the summary task was kicked off for the same room.
    assert rec.summarize_calls == [(1, "office")]


async def test_voice_answer_without_summaries(monkeypatch, stub_sdk):
    stub_sdk.config = make_settings(summarize_enabled=False)
    rec = _Recorder(monkeypatch, _LOOKUP)
    resp = await _dispatch(KiwixHandler(stub_sdk), "look up sourdough")
    assert rec.summarize_calls == []
    assert "follow up" not in resp.text


@pytest.mark.parametrize("core_config", [
    SimpleNamespace(use_stubs=True, ai_features=True),
    SimpleNamespace(use_stubs=True),   # a core before SDK 1.7: can't tell = on
], ids=["ai-on", "ai-attribute-missing"])
async def test_voice_answer_promises_summary_when_ai_on(monkeypatch, stub_sdk,
                                                        core_config):
    stub_sdk.core_config = core_config
    rec = _Recorder(monkeypatch, _LOOKUP)
    resp = await _dispatch(KiwixHandler(stub_sdk), "look up sourdough")
    assert "follow up with a summary" in resp.text
    assert rec.summarize_calls == [(1, "office")]


async def test_voice_answer_with_ai_features_off(monkeypatch, stub_sdk):
    # The household switched AI off: the core would refuse the Ollama
    # call, so no promise and no task — the same reply as the plugin's
    # own "Spoken summaries" toggle off.
    stub_sdk.core_config = SimpleNamespace(use_stubs=True, ai_features=False)
    rec = _Recorder(monkeypatch, _LOOKUP)
    resp = await _dispatch(KiwixHandler(stub_sdk), "look up sourdough")
    assert rec.summarize_calls == []
    assert "follow up" not in resp.text
    assert resp.text == (
        "Sourdough is bread made by fermenting dough. — from Sourdough, "
        "in the offline library."
    )


def test_summaries_on_needs_toggle_and_ai(stub_sdk):
    stub_sdk.core_config = SimpleNamespace(ai_features=True)
    assert answers.summaries_on(stub_sdk) is True
    stub_sdk.core_config = SimpleNamespace(ai_features=False)
    assert answers.summaries_on(stub_sdk) is False
    stub_sdk.core_config = SimpleNamespace()
    assert answers.summaries_on(stub_sdk) is True
    stub_sdk.config = make_settings(summarize_enabled=False)
    stub_sdk.core_config = SimpleNamespace(ai_features=True)
    assert answers.summaries_on(stub_sdk) is False


async def test_failure_strings_speak_as_is(monkeypatch, stub_sdk):
    rec = _Recorder(monkeypatch, "The offline library doesn't seem to cover that.")
    resp = await _dispatch(KiwixHandler(stub_sdk), "look up the void")
    assert resp.text == "The offline library doesn't seem to cover that."
    assert rec.summarize_calls == []


async def test_chat_tool_returns_context_with_source(monkeypatch, stub_sdk):
    rec = _Recorder(monkeypatch, _LOOKUP)
    handler = KiwixHandler(stub_sdk)
    resp = await handler.execute_from_tool({"query": "sourdough"}, CTX, None)
    assert rec.performs[0]["origin"] == "chat"
    assert "fermenting dough" in resp.text
    assert "[Source: wikipedia_en_simple — Sourdough, offline]" in resp.text
    # Chat never announces — the chat model owns the reply.
    assert rec.summarize_calls == []


async def test_chat_tool_requires_query(stub_sdk):
    resp = await KiwixHandler(stub_sdk).execute_from_tool({}, CTX, None)
    assert "What should I look up" in resp.text


async def test_execute_treats_transcript_as_query(monkeypatch, stub_sdk):
    rec = _Recorder(monkeypatch, _LOOKUP)
    intent = SimpleNamespace(transcript="tell me about sourdough bread")
    await KiwixHandler(stub_sdk).execute(intent, CTX, None)
    assert rec.performs[0]["question"] == "tell me about sourdough bread"
