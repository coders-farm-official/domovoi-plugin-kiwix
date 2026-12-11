"""ZIM article HTML → LLM/voice-suitable text. Stdlib only.

Wikipedia-family ZIM articles are full HTML pages with heavy chrome:
infoboxes, navboxes, reference lists, edit-section links. This module
reduces one to ``(section_title, text)`` pairs and builds from them:

* ``lead(html)`` — the first sentences of the lead section, spoken
  verbatim by the voice handler (the instant, extractive answer);
* ``build_context(html, query)`` — the lead plus the sections whose
  words best overlap the query, capped for a small local model.

The parser is deny-list based: content inside <script>/<style>/<table>/
figure/nav/aside/footer is dropped, as is anything under an element
whose class/id smells like wiki cruft (infobox, navbox, reference,
mw-editsection, ...). Everything else that lands in <p>/<li> text is
kept. Imperfect by design — a lost sentence is fine, swallowed chrome
is not.
"""

from __future__ import annotations

import re
from html import unescape
from html.parser import HTMLParser

_SKIP_TAGS = {"script", "style", "table", "nav", "aside", "footer", "figure",
              "figcaption", "sup", "math", "svg", "head"}
# Cruft detection is EXACT class/id tokens (plus a few known prefixes) —
# a substring regex here once skipped ENTIRE articles because modern
# Wikipedia stamps skin classes like "vector-toc-not-available" on the
# <html> element itself (found by the real-ZIM integration smoke).
_CRUFT_EXACT = {
    "infobox", "navbox", "vertical-navbox", "sidebar", "metadata",
    "reference", "references", "reflist", "hatnote", "thumb", "gallery",
    "toc", "catlinks", "noprint",
}
_CRUFT_PREFIXES = (
    "infobox", "navbox", "reflist", "mw-editsection", "mw-references",
    "catlinks", "hatnote",
)
# Void elements never emit an end tag — counting them into the skip
# depth would leave it permanently inflated after (e.g.) the <meta>
# tags inside <head>, silently swallowing the whole body. Found by the
# real-ZIM integration smoke.
_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input",
              "link", "meta", "param", "source", "track", "wbr"}


def _is_cruft(attrs) -> bool:
    for key, value in attrs:
        if key not in ("class", "id") or not value:
            continue
        for token in value.split():
            token = token.lower()
            if token in _CRUFT_EXACT or token.startswith(_CRUFT_PREFIXES):
                return True
    return False
_HEADING_TAGS = {"h2", "h3"}
# Sections that never help an answer.
_SKIP_SECTIONS_RE = re.compile(
    r"^(references|external links|see also|further reading|notes|"
    r"bibliography|sources|gallery)$",
    re.I,
)
_SENTENCE_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'])")
_WORD_RE = re.compile(r"[a-z0-9]+")


class _SectionParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.sections: list[tuple[str, list[str]]] = [("", [])]
        self._skip_depth = 0
        self._heading: str | None = None
        self._text_tag_depth = 0
        self._buf: list[str] = []

    def handle_starttag(self, tag, attrs):
        is_structural = tag in ("html", "body", "main", "article")
        if self._skip_depth or tag in _SKIP_TAGS or (
            not is_structural and _is_cruft(attrs)
        ):
            if tag not in _VOID_TAGS:
                self._skip_depth += 1
            return
        if tag in _HEADING_TAGS:
            self._flush()
            self._heading = ""
        elif tag in ("p", "li") and self._heading is None:
            self._text_tag_depth += 1

    def handle_endtag(self, tag):
        if self._skip_depth:
            # Mirror the void guard: an XHTML-style <br/> fires both
            # handlers and must not unbalance the depth either.
            if tag not in _VOID_TAGS:
                self._skip_depth -= 1
            return
        if tag in _HEADING_TAGS and self._heading is not None:
            title = " ".join(self._heading.split())
            self.sections.append((title, []))
            self._heading = None
        elif tag in ("p", "li") and self._text_tag_depth:
            self._text_tag_depth -= 1
            if not self._text_tag_depth:
                self._flush()

    def handle_data(self, data):
        if self._skip_depth:
            return
        if self._heading is not None:
            self._heading += data
        elif self._text_tag_depth:
            self._buf.append(data)

    def _flush(self):
        text = " ".join("".join(self._buf).split())
        self._buf = []
        # Drop citation stubs like [1] [note 2] and edit markers.
        text = re.sub(r"\[\s*(?:note\s*)?\d+\s*\]|\[edit\]", "", text).strip()
        if text:
            self.sections[-1][1].append(text)


def extract_sections(html: str) -> list[tuple[str, str]]:
    """``(section_title, text)`` pairs; index 0 is the lead (title "")."""
    parser = _SectionParser()
    try:
        parser.feed(unescape(html) if "&lt;" in html[:200] else html)
        parser.close()
    except Exception:  # noqa: BLE001 — malformed HTML: keep what we got
        pass
    out: list[tuple[str, str]] = []
    for title, paras in parser.sections:
        if title and _SKIP_SECTIONS_RE.match(title.strip()):
            continue
        text = " ".join(paras).strip()
        if text:
            out.append((title, text))
    return out


def lead(html: str, *, max_sentences: int = 3, max_chars: int = 550) -> str:
    """The article's opening sentences — the instant spoken answer."""
    return lead_of(extract_sections(html), max_sentences=max_sentences, max_chars=max_chars)


def lead_of(sections: list[tuple[str, str]], *, max_sentences: int = 3,
            max_chars: int = 550) -> str:
    """:func:`lead` from sections already parsed (no parse here)."""
    if not sections:
        return ""
    text = sections[0][1]
    sentences = _SENTENCE_RE.split(text)
    spoken = " ".join(sentences[:max_sentences]).strip()
    if len(spoken) > max_chars:
        spoken = spoken[:max_chars].rsplit(" ", 1)[0].rstrip(",;: ") + "…"
    return spoken


def build_context(html: str, query: str, *, max_chars: int = 3000) -> str:
    """Lead + best query-matching sections, capped — the RAG context."""
    return context_of(extract_sections(html), query, max_chars=max_chars)


def context_of(sections: list[tuple[str, str]], query: str, *, max_chars: int = 3000) -> str:
    """:func:`build_context` from sections already parsed (no parse here)."""
    if not sections:
        return ""
    query_words = set(_WORD_RE.findall(query.lower()))

    def score(item: tuple[str, str]) -> int:
        title, text = item
        words = set(_WORD_RE.findall((title + " " + text[:800]).lower()))
        return len(query_words & words)

    ordered = [sections[0]] + sorted(sections[1:], key=score, reverse=True)
    parts: list[str] = []
    used = 0
    for title, text in ordered:
        chunk = (f"{title}: " if title else "") + text
        room = max_chars - used
        if room <= 100:
            break
        if len(chunk) > room:
            chunk = chunk[:room].rsplit(" ", 1)[0] + "…"
        parts.append(chunk)
        used += len(chunk) + 2
    return "\n\n".join(parts)
