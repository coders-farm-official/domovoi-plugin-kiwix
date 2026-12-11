"""KiwixHandler — the plugin's voice + chat surface.

Voice (the progressive answer):

  "look up quantum entanglement"
  "search the library for red pandas"
  "what does the encyclopedia say about sourdough"

The reply speaks the article's LEAD SENTENCES immediately (extractive —
deterministic, offline, sub-second) with attribution. When spoken
summaries are enabled (and the household's AI features are on), a
background task summarizes the full article
with the local Ollama model and announces the result into the same room
via ``sdk.speech`` ("About <title> — what I've summarized here is: …").
The announce plane waits out any in-flight TTS, so the hand-off
finishes the current sentence naturally.

Chat: ``chat_exposed`` — the tool model can consult the offline library
mid-conversation; ``execute_from_tool`` returns extracted context with
a source tag, which quietly turns chat mode into RAG over the ZIMs.

# band rationale: 460 — general plugin space. Every pattern leads with
# a distinctive verb pair ("look up", "search the library for", "what
# does the encyclopedia say about") — no overlap with core library's
# "find X in my library" (310) or music's greedy play (300).

``requires_network = "no"``: search, fetch, and extraction are LAN/
local; summarization is a background nicety against localhost Ollama —
its absence degrades to extract-only, never an error.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from domovoi.sdk import (
    Context,
    FastPath,
    Handler,
    HandlerDisplay,
    Intent,
    PluginSDK,
    Response,
)

from domovoi_plugin_kiwix import answers

log = logging.getLogger(__name__)

_LOOKUP_RE = re.compile(r"^look up (?:the )?(?P<q>.+)$")
_SEARCH_RE = re.compile(r"^search (?:the )?library for (?P<q>.+)$")
_ENCYC_RE = re.compile(
    r"^what does the (?:encyclopedia|library) say about (?P<q>.+)$"
)


class KiwixHandler(Handler):
    name = "kiwix"
    priority_band = 460
    requires_network = "no"
    chat_exposed = True
    display = HandlerDisplay(
        label="Offline library", tone="info", icon="web/static/icon.svg"
    )

    tool_schema = {
        "name": "kiwix",
        "description": (
            "Consult the household's OFFLINE knowledge library (Kiwix "
            "archives: encyclopedia, medical reference, repair guides, "
            "dictionary — whatever is installed). Use it to ground "
            "factual answers: it returns extracted article text with a "
            "source tag. Example: 'look up quantum entanglement'."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Topic or question to research.",
                },
            },
            "required": ["query"],
        },
    }

    def __init__(self, sdk: PluginSDK) -> None:
        self.sdk = sdk
        self.fast_paths = [
            FastPath(_LOOKUP_RE, KiwixHandler._from_match),
            FastPath(_SEARCH_RE, KiwixHandler._from_match),
            FastPath(_ENCYC_RE, KiwixHandler._from_match),
        ]

    async def _from_match(self, m, ctx, session):
        return await self._lookup(ctx, m.group("q").strip(), asked=m.string)

    # ─── Entry points ───────────────────────────────────────────────────

    async def execute(
        self, intent: Intent, ctx: Context, session: AsyncSession
    ) -> Response:
        # Tool-routed without a fast-path match — a lookup is read-only,
        # so best-effort the whole transcript (radio's precedent).
        return await self._lookup(ctx, intent.transcript.strip(),
                                  asked=intent.transcript)

    async def execute_from_tool(
        self, args: dict[str, Any], ctx: Context, session: AsyncSession
    ) -> Response:
        query = (args.get("query") or "").strip()
        if not query:
            return self._reply(ctx, "What should I look up?")
        result = await answers.perform(
            self.sdk, query, room_id=ctx.room_id, origin="chat",
            person_id=_person(ctx), record=not answers.asked_in_chat(ctx),
        )
        if isinstance(result, str):
            return self._reply(ctx, result)
        return self._reply(ctx, result.answer or answers.chat_text(self.sdk, result, query))

    # ─── The progressive voice answer ───────────────────────────────────

    async def _lookup(self, ctx: Context, query: str,
                      asked: str | None = None) -> Response:
        if not query:
            return self._reply(ctx, "What should I look up?")
        result = await answers.perform(
            self.sdk, query, room_id=ctx.room_id, origin="voice",
            asked=asked, person_id=_person(ctx),
            # Said or typed in a chat: private like the chat, so not kept
            # in the household's History (R7-KIWIX-1).
            record=not answers.asked_in_chat(ctx),
        )
        if isinstance(result, str):
            return self._reply(ctx, result)

        # Off with the plugin's toggle OR the household's AI switch — the
        # same test perform() used for the row's status.
        summarizing = answers.summaries_on(self.sdk)
        if summarizing:
            answers.summarize_soon(self.sdk, result, ctx.room_id)

        return self._reply(
            ctx,
            answers.voice_text(result, promise=summarizing and bool(ctx.room_id)),
        )

    def _reply(self, ctx: Context, text_: str) -> Response:
        return Response(
            text=text_,
            session_id=ctx.session_id,
            matched_handler=self.name,
        )


def _person(ctx: Any) -> int | None:
    """Who asked, when voice ID knew (``Context.person_id``); None on a
    core or a turn that doesn't say. History shows it to admins only."""
    pid = getattr(ctx, "person_id", None)
    return pid if isinstance(pid, int) and not isinstance(pid, bool) else None
