"""Kiwix HTTP client — built on the STABLE endpoints only.

kiwix-serve's public API contract (per its docs) is /search, /raw and
/catalog/v2; /suggest is private and may change without notice, so it
sits behind a feature flag and its failures are always soft. XML is
parsed namespace-tolerantly (localname matching) because the OPDS feed
mixes Atom/OpenSearch/kiwix namespaces.

The same client class serves two bases: the LOCAL managed server
(search/raw/local catalog) and the REMOTE official library
(library.kiwix.org) for the download manager's catalog browser.

The httpx client is injected as a factory (``sdk.http.client``) so this
module has zero direct dependencies and tests can hand in a canned
double. Transport failures return None/[] — the caller decides what an
unanswered server means.
"""

from __future__ import annotations

import json
import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any, Callable
from urllib.parse import unquote, urljoin, urlsplit

log = logging.getLogger(__name__)

# What one answer may be (security review 2026-11-23 L60): bodies are
# read up to a cap, and redirects are followed only on the server's own
# origin, never to another host.
MAX_BODY_BYTES = 16 * 1024 * 1024
#: The most of an article's HTML a lookup parses (R7-KIWIX-11): far more
#: than a lead and a few sections, and a bounded parse for an oversized
#: or crafted article.
ARTICLE_MAX_CHARS = 2 * 1024 * 1024
MAX_FEED_BYTES = 64 * 1024 * 1024   # a whole remote catalog listing
MAX_REDIRECTS = 3
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})


class _TooBig(Exception):
    pass


def path_shape(url: str) -> str:
    """A request URL with what was asked taken out: an article's path
    and any query string become an ellipsis (what a log line may say)."""
    parts = urlsplit(url)
    path = parts.path
    m = re.match(r"(/raw/[^/]+/content/)", path)
    if m:
        path = m.group(1) + "\u2026"
    # Never a user name or password written into the URL (R7-KIWIX-13).
    host = parts.netloc.rpartition("@")[2]
    shaped = f"{parts.scheme}://{host}{path}" if parts.scheme else path
    return shaped + ("?\u2026" if parts.query else "")


# The HTTP library logs every request's full URL at INFO. For the Kiwix
# servers this client talks to, that URL is the question (an article
# path, a search pattern): the filter logs only its shape.
_SCRUB_BASES: set[str] = set()


class _ScrubKiwixUrls(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 2 and _SCRUB_BASES:
            url = str(args[1])
            if any(url.startswith(b) for b in _SCRUB_BASES):
                record.args = (args[0], path_shape(url), *args[2:])
        return True


_SCRUB_FILTER = _ScrubKiwixUrls()


def _install_scrub(base_url: str) -> None:
    _SCRUB_BASES.add(base_url)
    lg = logging.getLogger("httpx")
    if _SCRUB_FILTER not in lg.filters:
        lg.addFilter(_SCRUB_FILTER)


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urlsplit(url)
    port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
    return parts.scheme, (parts.hostname or "").lower(), port


class _Body:
    """A response read whole, within its cap."""

    def __init__(self, status_code: int, headers: Any, content: bytes,
                 encoding: str | None) -> None:
        self.status_code = status_code
        self.headers = headers
        self.content = content
        self._encoding = encoding or "utf-8"

    @property
    def text(self) -> str:
        return self.content.decode(self._encoding, errors="replace")

    def json(self) -> Any:
        return json.loads(self.text)


class SearchRefused(Exception):
    """The server answered the search with a 4xx (not 404/408): it is up
    and said no
    (e.g. books in different languages in one /search). Distinct from
    ``None`` (unreachable / 5xx / timeout). ``detail`` is the server's
    own explanation."""

    def __init__(self, status: int, detail: str) -> None:
        super().__init__(f"HTTP {status}: {detail}")
        self.status = status
        self.detail = detail


def _refusal_detail(body: str) -> str:
    """kiwix-serve's 4xx body is ``<error>..</error><detail>..</detail>``
    pieces (not always well-formed XML, so matched by pattern); keep the
    readable text, fall back to the raw body."""
    parts = [
        " ".join(p.split())
        for p in re.findall(r"<(?:error|detail)>(.*?)</(?:error|detail)>",
                            body, re.S)
    ]
    parts = [p for p in parts if p]
    if parts:
        return "; ".join(parts)[:500]
    return " ".join(body.split())[:500]


@dataclass(frozen=True)
class SearchHit:
    title: str
    book: str            # ZIM name the hit lives in
    path: str            # content path inside the ZIM
    snippet: str


@dataclass(frozen=True)
class CatalogEntry:
    uuid: str
    name: str            # ZIM name (URL identity)
    title: str
    description: str
    language: str
    category: str
    tags: tuple[str, ...] = ()
    size_bytes: int = 0
    article_count: int = 0
    media_count: int = 0
    download_url: str = ""       # remote catalog only
    illustration_path: str = ""  # server-relative
    flavour: str = ""            # maxi | nopic | mini | "" (one flavour)
    updated: str = ""            # ISO date of this dump

    @property
    def has_fts(self) -> bool:
        """The catalog tags carry ``_ftindex:yes|no`` — archives without
        a full-text index must be excluded from /search targets."""
        return "_ftindex:no" not in self.tags

    @property
    def has_pictures(self) -> bool:
        """``_pictures:no`` (and the nopic/mini flavours) = text only."""
        return "_pictures:no" not in self.tags and self.flavour not in ("nopic", "mini")


@dataclass(frozen=True)
class CatalogLanguage:
    code: str            # ISO 639-3, as the catalog's lang= takes it
    name: str
    count: int


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _findtext(elem: ET.Element, name: str) -> str:
    for child in elem.iter():
        if _local(child.tag) == name:
            # itertext: snippet highlights may arrive as real child
            # elements (<b>term</b>) — .text alone would truncate there.
            return "".join(child.itertext()).strip()
    return ""


# Hit links come back as /viewer#<book>/<path> or /content/<book>/<path>
# (with an optional server root prefix) depending on version.
_LINK_RE = re.compile(r"(?:/viewer#|/content/)([^/]+)/(.+?)(?:[?#]|$)")


class KiwixClient:
    def __init__(
        self,
        http_factory: Callable[..., Any],
        base_url: str,
        *,
        timeout: float = 5.0,
    ) -> None:
        self._http_factory = http_factory
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        _install_scrub(self.base_url)

    async def _send(self, client: Any, url: str, params: Any, cap: int) -> Any | None:
        """GET ``url`` within ``cap`` bytes, following redirects only on
        the same origin. None when a redirect leaves it or loops."""
        home = _origin(self.base_url)
        for _ in range(MAX_REDIRECTS + 1):
            resp = await self._read(client, url, params, cap)
            location = (getattr(resp, "headers", None) or {}).get("location")
            if resp.status_code not in _REDIRECT_CODES or not location:
                return resp
            target = urljoin(url, location)
            if _origin(target) != home:
                log.warning("kiwix: %s redirected to another host; not followed",
                            path_shape(url))
                return None
            url, params = target, None
        log.warning("kiwix: %s redirected too many times", path_shape(url))
        return None

    @staticmethod
    async def _read(client: Any, url: str, params: Any, cap: int) -> Any:
        kw = {"params": params} if params else {}
        stream = getattr(client, "stream", None)
        if stream is None:      # a canned test double
            return await client.get(url, **kw)
        async with stream("GET", url, **kw) as resp:
            declared = resp.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > cap:
                raise _TooBig
            buf = bytearray()
            async for chunk in resp.aiter_bytes():
                buf.extend(chunk)
                if len(buf) > cap:
                    raise _TooBig
            return _Body(resp.status_code, resp.headers, bytes(buf),
                         getattr(resp, "encoding", None))

    async def _fetch(self, path: str, params: Any, *, timeout: float | None,
                     cap: int) -> Any | None:
        """One GET of ``path``. None on a transport failure, a body over
        its cap or a redirect that leaves the server."""
        url = f"{self.base_url}{path}"
        try:
            async with self._http_factory(
                timeout=timeout or self.timeout, follow_redirects=False
            ) as client:
                return await self._send(client, url, params or None, cap)
        except _TooBig:
            log.warning("kiwix %s: answer over %d bytes; not read",
                        path_shape(url), cap)
            return None
        except Exception as e:  # noqa: BLE001 — transport failure = unreachable
            log.debug("kiwix %s failed: %s", path_shape(url), type(e).__name__)
            return None

    async def _get(self, path: str, params: dict | None = None,
                   *, timeout: float | None = None,
                   cap: int = MAX_BODY_BYTES) -> Any | None:
        resp = await self._fetch(path, params, timeout=timeout, cap=cap)
        if resp is None:
            return None
        if resp.status_code != 200:
            log.debug("kiwix %s returned HTTP %s", path_shape(path), resp.status_code)
            return None
        return resp

    # ── health ─────────────────────────────────────────────────────────

    async def total_books(self) -> int | None:
        """Cheap health probe: /catalog/v2/entries?count=0 answers with
        just the total. None = server unreachable."""
        resp = await self._get("/catalog/v2/entries", {"count": "0"})
        if resp is None:
            return None
        try:
            root = ET.fromstring(resp.text)
        except ET.ParseError:
            return None
        for child in root.iter():
            if _local(child.tag) == "totalResults":
                try:
                    return int(child.text or "0")
                except ValueError:
                    return None
        return 0

    # ── search (public) ────────────────────────────────────────────────

    async def search(
        self,
        pattern: str,
        *,
        book_ids: list[str],
        page_length: int = 10,
    ) -> list[SearchHit] | None:
        """Xapian FTS across the books with these UUIDs (must share a
        language and stay under the server's --searchLimit — the caller
        curates the list). UUIDs, not names: under ``-z`` the catalog
        reports date-stripped names that ``books.name`` REJECTS (found
        by the integration smoke) — ``books.id`` is alias-independent.
        None = server/transport problem (unreachable, 5xx, timeout);
        [] = genuinely no results. Raises ``SearchRefused`` when the
        server answers with a 4xx."""
        params: list[tuple[str, str]] = [
            ("pattern", pattern),
            ("format", "xml"),
            ("pageLength", str(page_length)),
        ]
        # Repeated books.id keys need the pairs form, not a dict.
        params += [("books.id", b) for b in book_ids]
        resp = await self._get_multi("/search", params)
        if resp is None:
            return None
        try:
            root = ET.fromstring(resp.text)
        except ET.ParseError as e:
            log.warning("kiwix search XML parse failed: %s", e)
            return None
        hits: list[SearchHit] = []
        for item in root.iter():
            if _local(item.tag) != "item":
                continue
            title = _findtext(item, "title")
            link = _findtext(item, "link")
            snippet = re.sub(r"<[^>]+>", "", _findtext(item, "description"))
            m = _LINK_RE.search(link)
            if not m:
                continue
            hits.append(
                SearchHit(
                    title=title,
                    book=unquote(m.group(1)),
                    path=unquote(m.group(2)),
                    snippet=" ".join(snippet.split()),
                )
            )
        return hits

    async def _get_multi(self, path: str, params: list[tuple[str, str]]) -> Any | None:
        resp = await self._fetch(path, params, timeout=None, cap=MAX_BODY_BYTES)
        if resp is None:
            return None
        if resp.status_code == 200:
            return resp
        # 404/408 mean no such endpoint / a timeout, not "I won't search
        # these": they stay unreachable (None).
        if 400 <= resp.status_code < 500 and resp.status_code not in (404, 408):
            detail = _refusal_detail(resp.text)
            log.warning("kiwix refused %s (HTTP %s): %s",
                        path, resp.status_code, detail)
            raise SearchRefused(resp.status_code, detail)
        log.debug("kiwix %s returned HTTP %s", path, resp.status_code)
        return None

    # ── suggest (PRIVATE api — soft-fail always) ───────────────────────

    async def suggest(self, book: str, term: str, count: int = 5) -> list[dict]:
        resp = await self._get(
            "/suggest", {"content": book, "term": term, "count": str(count)}
        )
        if resp is None:
            return []
        try:
            data = resp.json()
        except Exception:  # noqa: BLE001 — private API, shape may drift
            return []
        return [d for d in data if isinstance(d, dict) and d.get("path")]

    # ── raw article fetch (public) ─────────────────────────────────────

    async def raw_content(self, book: str, path: str) -> str | None:
        resp = await self._get(f"/raw/{book}/content/{path}", timeout=15.0)
        return resp.text[:ARTICLE_MAX_CHARS] if resp is not None else None

    # ── catalog (public, OPDS) ─────────────────────────────────────────

    async def catalog_entries(
        self, *, lang: str | None = None, query: str | None = None,
        name: str | None = None, count: int = -1, start: int = 0,
    ) -> list[CatalogEntry] | None:
        """``query`` is the library's free-text search (titles and
        descriptions: it does NOT match a book's machine name);
        ``name`` filters on that name exactly (OPDS ``name=``), and
        answers one entry per flavour (maxi, nopic, mini share a name)."""
        page = await self.catalog_page(
            lang=lang, query=query, name=name, count=count, start=start
        )
        return None if page is None else page[0]

    async def catalog_page(
        self, *, lang: str | None = None, query: str | None = None,
        name: str | None = None, category: str | None = None,
        tag: str | None = None, maxsize: int | None = None,
        count: int = -1, start: int = 0,
    ) -> tuple[list[CatalogEntry], int] | None:
        """One page of the catalog and its ``totalResults`` (the whole
        match, every page). The filters combine: ``category`` and ``tag``
        are the catalog's own (category=wikipedia, tag=medical),
        ``maxsize`` is in bytes. None = the library didn't answer."""
        params: dict[str, str] = {"count": str(count), "start": str(start)}
        if lang:
            params["lang"] = lang
        if query:
            params["q"] = query
        if name:
            params["name"] = name
        if category:
            params["category"] = category
        if tag:
            params["tag"] = tag
        if maxsize is not None:
            params["maxsize"] = str(int(maxsize))
        resp = await self._get("/catalog/v2/entries", params, timeout=20.0,
                               cap=MAX_FEED_BYTES)
        if resp is None:
            return None
        try:
            root = ET.fromstring(resp.text)
        except ET.ParseError as e:
            log.warning("kiwix catalog XML parse failed: %s", e)
            return None
        entries: list[CatalogEntry] = []
        total: int | None = None
        for node in root.iter():
            tag_name = _local(node.tag)
            if tag_name == "totalResults":
                try:
                    total = int((node.text or "0").strip())
                except ValueError:
                    total = None
            elif tag_name == "entry":
                parsed = self._parse_entry(node)
                if parsed is not None:
                    entries.append(parsed)
        return entries, (total if total is not None else start + len(entries))

    async def languages(self) -> list[CatalogLanguage] | None:
        """The catalog's languages (``/catalog/v2/languages``) with how
        many books each has."""
        root = await self._feed("/catalog/v2/languages")
        if root is None:
            return None
        out: list[CatalogLanguage] = []
        for entry in root:
            if _local(entry.tag) != "entry":
                continue
            code = _findtext(entry, "language")
            if not code:
                continue
            try:
                count = int(_findtext(entry, "count") or 0)
            except ValueError:
                count = 0
            out.append(CatalogLanguage(code=code, name=_findtext(entry, "title") or code,
                                       count=count))
        return out

    async def categories(self) -> list[str] | None:
        """The catalog's category names (``/catalog/v2/categories``)."""
        root = await self._feed("/catalog/v2/categories")
        if root is None:
            return None
        return [
            _findtext(entry, "title") for entry in root
            if _local(entry.tag) == "entry" and _findtext(entry, "title")
        ]

    async def illustration(self, uuid: str, size: int = 48) -> tuple[bytes, str] | None:
        """A book's catalog icon: ``(bytes, content type)``, or None."""
        resp = await self._get(
            f"/catalog/v2/illustration/{uuid}/", {"size": str(size)}, timeout=10.0
        )
        if resp is None:
            return None
        kind = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
        return bytes(resp.content), kind

    async def _feed(self, path: str) -> ET.Element | None:
        resp = await self._get(path, timeout=20.0, cap=MAX_FEED_BYTES)
        if resp is None:
            return None
        try:
            return ET.fromstring(resp.text)
        except ET.ParseError as e:
            log.warning("kiwix %s XML parse failed: %s", path, e)
            return None

    def _parse_entry(self, entry: ET.Element) -> CatalogEntry | None:
        name = _findtext(entry, "name")
        if not name:
            return None
        size = 0
        download_url = ""
        illustration = ""
        for child in entry.iter():
            if _local(child.tag) != "link":
                continue
            rel = child.get("rel", "")
            href = child.get("href", "")
            if "acquisition" in rel:
                download_url = href
                try:
                    size = int(child.get("length", "0"))
                except ValueError:
                    size = 0
            elif child.get("type", "").startswith("image/") and "illustration" in href:
                illustration = href
        raw_tags = _findtext(entry, "tags")
        counts = {
            "article_count": _findtext(entry, "articleCount"),
            "media_count": _findtext(entry, "mediaCount"),
        }
        return CatalogEntry(
            uuid=_findtext(entry, "id").removeprefix("urn:uuid:"),
            name=name,
            title=_findtext(entry, "title"),
            description=_findtext(entry, "summary"),
            language=_findtext(entry, "language"),
            category=_findtext(entry, "category"),
            tags=tuple(t for t in raw_tags.split(";") if t),
            size_bytes=size,
            article_count=int(counts["article_count"] or 0),
            media_count=int(counts["media_count"] or 0),
            download_url=download_url,
            illustration_path=illustration,
            flavour=_findtext(entry, "flavour"),
            updated=_findtext(entry, "updated"),
        )
