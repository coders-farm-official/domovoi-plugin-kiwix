"""The offline library as a lookup source (Domovoi SDK 1.8, ``ctx.add_lookup_source``).

Domovoi's chat and the phone app's chats at home ask their lookup
sources in the core's order: local first, then public APIs, then the
open web. This source is LOCAL: the core allowlists this plugin's slug as
one whose search never leaves the house, so it is asked with no
permission card and while the household's internet answer is "never", and
its answers are listed under the reply as "from your offline library".

That promise is kept here too: the search answers only while the Kiwix
server it would ask is on this network (the managed server on
127.0.0.1, or an external server URL whose host is local). An external URL
on the internet gets no question at all from this source; the Library tab
and the voice handler keep working with it as before.

* ``search(query)`` is the Library's own full-text search over the
  searchable archives (``server.search_plan``): titles and snippets.
* ``fetch(id)`` reads the article (``<book>/<path>``) and returns its
  text, section by section (``extract.extract_sections``), capped.

Nothing is recorded in the Library's History (security round 7,
R7-KIWIX-1). Only chats ask a lookup source, and a chat is private: a
home-server chat to the device that started it and the admins, the phone
app's own chat to the phone. The core hands a source only the words, so
the plugin can't tell a shared chat from a private one; it keeps none.
"""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import urlsplit

from domovoi_plugin_kiwix import answers, server
from domovoi_plugin_kiwix.client import SearchRefused

log = logging.getLogger(__name__)

#: Characters of an article's text handed back (the core caps at 64 KB).
FETCH_MAX_CHARS = 48_000
#: The licence of Wikipedia's (and its sister projects') text.
WIKIPEDIA_LICENCE = "CC BY-SA 4.0"
_WIKIMEDIA_BOOKS = ("wikipedia", "wiktionary", "wikivoyage", "wikibooks", "wikiquote", "wikisource",
                    "wikinews", "wikiversity")


def _is_local(base_url: str) -> bool:
    try:
        host = urlsplit(base_url).hostname or ""
    except ValueError:
        return False
    try:
        from domovoi import egress

        return bool(host) and egress.is_local_host(host)
    except Exception:  # noqa: BLE001 — an older core: only the box itself
        return host in ("127.0.0.1", "localhost", "::1")


def _licence(book: str) -> str | None:
    b = (book or "").lower()
    return WIKIPEDIA_LICENCE if b.startswith(_WIKIMEDIA_BOOKS) else None


# Words that say nothing about the topic ("what is the ..."), left out of
# the relevance score.
_STOP = frozenset(
    "a an and are as at be by can could did do does for from had has have how "
    "i in into is it its me my near of on or our please show some tell than "
    "that the their them there these this those to was we were what when "
    "where which who whom why will with would you your about any best find "
    "get give know look need want".split()
)
_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)


def _terms(text: str) -> set[str]:
    """Topic words, lowercased, a plural "s" dropped ("restaurants" ->
    "restaurant"), so "Lansing restaurants" meets "restaurant in Lansing"."""
    out = set()
    for w in _WORD_RE.findall((text or "").lower()):
        if w in _STOP or (len(w) < 2 and not w.isdigit()):
            continue
        if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.add(w)
    return out


def relevance(query: str, title: str, snippet: str) -> float:
    """How well a hit matches the question, 0.0-1.0. kiwix-serve's search
    gives no score (its XML has only title, link, snippet, book and word
    count) and its full-text search returns something for nearly any
    question, so the chat would read an unrelated article first ("COVID-19
    pandemic in Michigan" for "Lansing restaurants"). The share of the
    question's topic words found in the title counts most (0.7), then the
    share found in the snippet (0.3). No topic words: 0.0."""
    q = _terms(query)
    if not q:
        return 0.0
    in_title = len(q & _terms(title)) / len(q)
    in_snippet = len(q & _terms(snippet)) / len(q)
    return round(0.7 * in_title + 0.3 * in_snippet, 3)


def _hit(**kw: Any) -> Any:
    from domovoi.sdk import LookupHit

    if "licence" not in getattr(LookupHit, "__dataclass_fields__", {}):
        kw.pop("licence", None)
    return LookupHit(**kw)


def _doc(**kw: Any) -> Any:
    from domovoi.sdk import LookupDocument

    if "licence" not in getattr(LookupDocument, "__dataclass_fields__", {}):
        kw.pop("licence", None)
    return LookupDocument(**kw)


class KiwixLookupSource:
    slug = "kiwix"
    name = "your offline library"
    lookup_class = "local"

    def __init__(self, sdk: Any) -> None:
        self._sdk = sdk

    def _client(self) -> Any | None:
        client = server.local_client(self._sdk)
        if client is None:
            return None
        if not _is_local(client.base_url):
            log.info("kiwix lookup source: the Kiwix server isn't on this network; not asked")
            return None
        return client

    async def search(self, query: str, *, limit: int = 3) -> list[Any]:
        if not (query or "").strip():
            return []
        # The search fills a trace as every lookup does; it is never kept.
        tr = answers.Trace(question=query, pattern=query, origin="lookup_source", keep=False)
        client = self._client()
        if client is None:
            return []
        # The Library's own search (one /search per language group, the
        # first group with hits wins); no title-suggest fallback here.
        found = await answers.search_library(
            self._sdk, client, query, tr,
            page_length=max(3, min(int(limit), 10)), suggest=False,
        )
        hits = [] if isinstance(found, str) else found
        out = []
        for h in hits or []:
            if not h.title or not h.book or not h.path:
                continue
            out.append(_hit(id=f"{h.book}/{h.path}", title=h.title, snippet=h.snippet or "", url=None,
                            section=h.book, licence=_licence(h.book),
                            score=relevance(query, h.title, h.snippet or "")))
        # Best match first (a stable sort keeps the library's own order on ties).
        out.sort(key=lambda h: h.score, reverse=True)
        return out[: max(1, int(limit))]

    async def fetch(self, id: str) -> Any | None:
        client = self._client()
        book, sep, path = str(id or "").partition("/")
        if client is None or not sep or not book or not path:
            return None
        html = await client.raw_content(book, path)
        # Off the event loop, with a time limit (R7-KIWIX-11; delta item 4).
        sections = await answers.parse_sections(html)
        if not sections:
            return None
        text = "\n\n".join((f"{t}: {body}" if t else body) for t, body in sections)[:FETCH_MAX_CHARS]
        title = path.rsplit("/", 1)[-1].replace("_", " ")
        return _doc(id=id, title=title, text=text, url=None, section=book, licence=_licence(book))


def register(ctx: Any, sdk: Any) -> bool:
    """Register the source on a core that has lookup sources (SDK 1.8);
    an older core has no ``add_lookup_source`` and this does nothing."""
    if not hasattr(ctx, "add_lookup_source"):
        return False
    ctx.add_lookup_source(KiwixLookupSource(sdk))
    return True
