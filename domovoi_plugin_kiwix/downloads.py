"""Archive download queue — multi-gigabyte, resumable, disk-guarded.

Rows in ``kiwix_downloads`` are the durable truth (the blueprint's
bus-is-not-durable rule): the downloader worker runs up to "Downloads at
once" of them side by side (1.2.3; each streams into its own
``<zim_dir>/.incoming/<name>.part`` with HTTP Range resume), then moves
each finished file into the archive folder
— where the watchdog's ZIM-set signature notices it and recreates the
container. Progress writes are throttled to whole-percent steps so the
realtime channel stays calm (the snapshot-churn discipline).

Cancellation is cooperative: the API flips the row to ``cancelled`` and
the chunk loop notices within one buffer.

Claiming (1.2.3): :func:`claim_next` takes the SMALLEST pending row
(unknown sizes last, then first come first served), row-locked with
``FOR UPDATE SKIP LOCKED``, and stamps it with this process's run id and
a heartbeat the worker keeps touching. A row still ``active`` whose
heartbeat is older than CLAIM_STALE_SEC belongs to a process that is
gone (a restart, a crash): it goes back to ``pending`` and resumes from
its .part. A live claim is never taken; a download that finds its row is
no longer its own stops without touching the file. Before a row starts,
the disk must hold what every running download still has to write plus
this one (times the safety factor), or the row fails saying so.

What may be downloaded, and to where, is deliberately narrow: the URL
must come from the configured library (its own origin, or the origin
the library's catalog entry for that book names), the destination is a
plain ``<name>.zim`` basename inside ``zim_dir``, the transfer has a
timeout and a size ceiling, and the finished file must actually be a
ZIM archive before the row is marked done — library links point at
``.meta4`` metalink descriptions, which are followed to the real
archive rather than saved under a ``.zim`` name.

A metalink from the library's load balancer lists only third-party
mirrors (mirror.download.kiwix.org, university and community mirrors),
never its own host. Those are used when the metalink states the
archive's SHA-256: the finished file must hash to it, so a mirror can
serve the bytes but cannot change them. Without a checksum only the
metalink's own host is trusted (plugin board F-P008, found again in the
rc2 smoke: every real download failed "refusing to guess").
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import shutil
import uuid
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

from sqlalchemy import text

from domovoi.sdk import PluginSDK, net_safety

from domovoi_plugin_kiwix import SCHEMA, provision
from domovoi_plugin_kiwix.client import KiwixClient
from domovoi_plugin_kiwix.public import public_url

log = logging.getLogger(__name__)

_CHUNK = 1 << 20                    # 1 MiB read chunks
# This process's claim on the rows it runs (a new id every start, so a
# restart never mistakes the old process's rows for its own).
RUN_ID = uuid.uuid4().hex
# A claim whose heartbeat is older than this was left by a process that
# is gone. The worker touches its claims every tick (10 s by default).
CLAIM_STALE_SEC = 120
DOWNLOADS_AT_ONCE_MAX = 3
_PROGRESS_STEP = 0.01               # persist/notify every whole percent

# Every ZIM file starts with these four bytes.
ZIM_MAGIC = b"ZIM\x04"
# A destination filename is a bare basename and nothing else.
DEST_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]*\.zim")
# Library download links describe the archive with a metalink instead of
# serving it directly.
METALINK_SUFFIXES = (".meta4", ".metalink")
# A metalink lists a SHA-1 for every 4 MiB piece, so it grows with the
# archive: the full English Wikipedia's (127 GB, maxi) is 1.8 MB. Up to
# 1.2.0 the cap was 256 KB and a bigger description was cut short, failed
# to parse, and read as "no archive and no checksum" (owner's install,
# 2026-10-17). A description over the cap is now refused, never cut.
METALINK_MAX_BYTES = 16 * 2**20
# The library's own checksum file beside each archive (<archive>.sha256,
# "<hex>  <file name>"), asked for when a metalink states no SHA-256.
SIDECAR_SUFFIX = ".sha256"
SIDECAR_MAX_BYTES = 4096
# Headroom over the size the catalog declared before a transfer is
# treated as runaway.
SIZE_SLACK = 1.05


def origin_of(url: str) -> tuple[str, str, int] | None:
    """``(scheme, host, port)`` for an http(s) URL, else None."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return None
    return (parts.scheme, parts.hostname.lower(), port)


def url_basename(url: str) -> str:
    """The last path segment, with backslashes treated as separators and
    any query string or fragment already gone."""
    path = urlsplit(url).path.replace("\\", "/")
    return os.path.basename(path.rsplit("/", 1)[-1])


def dest_filename(url: str, book_name: str) -> str:
    """The file this download writes: a basename matching
    ``[A-Za-z0-9._-]+.zim`` inside ``zim_dir`` and never a path. A URL
    tail that is not a usable name (query junk, separators, dots) falls
    back to the book's own name."""
    tail = url_basename(url)
    for suffix in METALINK_SUFFIXES:
        if tail.lower().endswith(suffix):
            tail = tail[: -len(suffix)]
    if not tail.lower().endswith(".zim"):
        tail += ".zim"
    if DEST_RE.fullmatch(tail):
        return tail
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", book_name).strip("-.")
    return f"{safe or 'archive'}.zim"


async def catalog_download_urls(sdk: PluginSDK, book_name: str) -> list[str]:
    """Every download URL the configured library lists for ``book_name``:
    one per flavour (maxi, nopic, mini share a name). Empty when the
    library doesn't answer or doesn't have it.

    Looked up with the catalog's ``name=`` filter. The free-text ``q=``
    search this used before matches titles and descriptions, never the
    machine name, so every archive the page offered was refused as "not
    listed" (plugin board F-P023)."""
    remote = KiwixClient(
        sdk.http.client, str(sdk.config.remote_catalog_url), timeout=20.0
    )
    entries = await remote.catalog_entries(name=book_name, count=50)
    return [
        entry.download_url for entry in entries or []
        if entry.name == book_name and entry.download_url
    ]


async def check_download_url(
    sdk: PluginSDK, url: str, book_name: str
) -> str | None:
    """None when this URL may be fetched, otherwise the reason it may
    not. Accepted: the configured library's own origin, or the origin
    its catalog entry for this book points at (the library's mirror)."""
    origin = origin_of(url)
    if origin is None:
        return "download URL must be an http:// or https:// address"
    library = origin_of(str(sdk.config.remote_catalog_url))
    # Plain http only when the configured library itself is plain http
    # (one on the house network): anyone on the path could otherwise
    # choose the bytes and the checksum (R7-KIWIX-3).
    if origin[0] != "https" and (library is None or library[0] != "http"):
        return "download URL must be an https:// address"
    if library is not None and origin == library:
        return None
    listed = await catalog_download_urls(sdk, book_name)
    if not listed:
        return (
            f"{book_name} is not listed by the library at "
            f"{public_url(str(sdk.config.remote_catalog_url))} — Domovoi only downloads "
            f"archives that library offers"
        )
    for candidate in listed:
        if origin_of(candidate) == origin and url_basename(candidate) == url_basename(url):
            return None
    return (
        f"that download URL is not the one the library lists for "
        f"{book_name} — refusing to fetch it"
    )


def _local_tag(node: ET.Element) -> str:
    return node.tag.rsplit("}", 1)[-1]


@dataclass(frozen=True)
class Metalink:
    """What a metalink states about its archive."""

    urls: tuple[str, ...]          # the <file>'s <url>s, best first
    sha256: str | None
    size: int | None


_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def parse_metalink(body: bytes) -> Metalink:
    """The archive's download URLs (the ``<url>`` children of ``<file>``
    only: a metalink also has a ``<publisher><url>``, the project's home
    page, which is not a download), and the SHA-256 and size it states
    (``<hash type="sha-256">`` and ``<size>`` under ``<file>``; a piece
    hash has no type and is never taken for the whole file's). Raises
    ValueError when the document is not XML (for one, cut short)."""
    try:
        root = ET.fromstring(body)
    except ET.ParseError as e:
        raise ValueError(f"not a readable metalink: {e}") from e
    urls: list[str] = []
    sha256: str | None = None
    size: int | None = None
    for file_node in root.iter():
        if _local_tag(file_node) != "file":
            continue
        for node in file_node:
            tag = _local_tag(node)
            value = (node.text or "").strip()
            if tag == "url" and origin_of(value) is not None:
                urls.append(value)
            elif tag == "hash" and node.get("type", "").lower() in ("sha-256", "sha256"):
                if sha256 is None and _SHA256_RE.fullmatch(value.lower()):
                    sha256 = value.lower()
            elif tag == "size" and value.isdigit() and size is None:
                size = int(value)
    return Metalink(urls=tuple(urls), sha256=sha256, size=size)


def metalink_urls(body: bytes) -> list[str]:
    """The http(s) URLs a metalink offers for the archive (none when it
    can't be read)."""
    try:
        return list(parse_metalink(body).urls)
    except ValueError:
        return []


def metalink_checksum(body: bytes) -> tuple[str | None, int | None]:
    """``(sha256 hex, size)`` the metalink states for the archive, each
    None when absent, malformed or unreadable."""
    try:
        meta = parse_metalink(body)
    except ValueError:
        return None, None
    return meta.sha256, meta.size


def parse_sidecar(text: str, file_name: str) -> str | None:
    """The SHA-256 in a ``<archive>.sha256`` file (``<hex>  <name>``, the
    sha256sum format), when it names this archive or no file at all."""
    parts = text.strip().split()
    if not parts or not _SHA256_RE.fullmatch(parts[0].lower()):
        return None
    if len(parts) > 1 and parts[1].lstrip("*") != file_name:
        return None
    return parts[0].lower()


_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
MAX_REDIRECTS = 5


class _Refused(RuntimeError):
    """A redirect the download may not follow."""


async def _open_get(
    client: Any, url: str, *, headers: dict[str, str] | None = None,
    same_origin_only: bool = False, max_redirects: int = MAX_REDIRECTS,
) -> Any:
    """GET ``url`` as a stream, following redirects by hand (security
    round 7, R7-KIWIX-2). ``url`` itself was checked before (the library's
    own origin or the origin its catalogue names, or a mirror already held
    to https on the public internet), so it and redirects on its own origin
    are taken; a redirect to another origin is followed only to an https
    address on the public internet (``net_safety``, the core's outbound
    check), never to the house network or loopback, and not at all with
    ``same_origin_only`` (a checksum file, or bytes with no checksum to
    hold them to). Returns an :class:`_Entered` (``async with`` gives the
    response; ``close()`` when it isn't wanted)."""
    start = origin_of(url)
    current = url
    for _hop in range(max_redirects + 1):
        if origin_of(current) != start:
            if same_origin_only:
                raise _Refused(f"{_host(url)} sent the download to another host")
            if not current.lower().startswith("https://"):
                raise _Refused(f"{_host(url)} sent the download to a plain-http address")
            try:
                reason = await asyncio.to_thread(net_safety.check_outbound_url, current)
            except Exception as e:  # noqa: BLE001 — an unresolvable host is refused
                reason = str(e) or "unresolvable"
            if reason is not None:
                raise _Refused(
                    f"{_host(url)} sent the download to {_host(current)}, which "
                    "isn't a public internet address"
                )
        stream = getattr(client, "stream", None)
        if stream is None:      # a canned test double: whole answers
            cm = None
            response = await client.get(current, headers=headers, follow_redirects=False)
        else:
            cm = stream("GET", current, headers=headers, follow_redirects=False)
            response = await cm.__aenter__()
        opened = _Entered(cm, response)
        if response.status_code not in _REDIRECT_CODES:
            return opened
        location = (getattr(response, "headers", None) or {}).get("location")
        await opened.close()
        if not location:
            raise _Refused(f"{_host(current)} redirected without saying where")
        current = urljoin(current, location)
    raise _Refused(f"more than {max_redirects} redirects from {_host(url)}")


_SMALL_CHUNK = 64 * 1024


async def _read_capped(response: Any, max_bytes: int) -> bytes | None:
    """The body, read a piece at a time; None as soon as it passes
    ``max_bytes`` (declared or as it arrives), so an endless answer is
    never held whole (R7-KIWIX-10)."""
    try:
        if int((getattr(response, "headers", None) or {}).get("content-length") or 0) > max_bytes:
            return None
    except ValueError:
        pass
    aiter = getattr(response, "aiter_bytes", None)
    if aiter is None:           # a canned test double: a whole answer
        content = bytes(response.content)
        return None if len(content) > max_bytes else content
    body = bytearray()
    async for chunk in aiter(_SMALL_CHUNK):
        body += chunk
        if len(body) > max_bytes:
            return None
    return bytes(body)


async def _fetch_small(client: Any, url: str, max_bytes: int, *,
                       same_origin_only: bool = False) -> tuple[int, bytes | None]:
    """``(status, body)`` of a small file (a download description, a
    checksum file) through :func:`_open_get`; the body is None past
    ``max_bytes`` or on a status other than 200."""
    async with await _open_get(client, url, same_origin_only=same_origin_only) as resp:
        status = int(resp.status_code)
        body = await _read_capped(resp, max_bytes) if status == 200 else None
    return status, body


async def _sidecar_sha256(client: Any, metalink_url: str) -> str | None:
    """The library's ``.sha256`` file beside the archive, read over https
    from the host the metalink came from (the library's own download host,
    already checked against the catalog when the row was queued)."""
    archive_url = _archive_url_of(metalink_url)
    if not archive_url.lower().startswith("https://"):
        return None
    try:
        # Only from the metalink's own host: a checksum another host
        # chose would vouch for whatever bytes that host chose (R7-KIWIX-3).
        _status, body = await _fetch_small(client, archive_url + SIDECAR_SUFFIX,
                                           SIDECAR_MAX_BYTES, same_origin_only=True)
    except Exception as e:  # noqa: BLE001 — no checksum file is an answer too
        log.info("kiwix: no checksum file beside %s: %s", archive_url, e)
        return None
    if body is None:
        return None
    got = parse_sidecar(body.decode("ascii", "replace"), url_basename(archive_url))
    if got is not None:
        log.info("kiwix: sha-256 for %s from the library's checksum file",
                 url_basename(archive_url))
    return got


def _archive_url_of(metalink_url: str) -> str:
    for suffix in METALINK_SUFFIXES:
        if metalink_url.lower().endswith(suffix):
            return metalink_url[: -len(suffix)]
    return metalink_url


@dataclass(frozen=True)
class ArchiveSource:
    """Where an archive's bytes may come from (best first) and what they
    must be: the SHA-256 and size the library's metalink states, when it
    states them."""

    urls: tuple[str, ...]
    sha256: str | None = None
    size: int | None = None


async def _mirror_is_fetchable(url: str) -> bool:
    """A third-party mirror is https and on the public internet (the
    shared outbound-URL check: a metalink must not point the server at
    the house network)."""
    if not url.lower().startswith("https://"):
        return False
    try:
        reason = await asyncio.to_thread(net_safety.check_outbound_url, url)
    except Exception as e:  # noqa: BLE001 — an unresolvable host is not fetchable
        reason = str(e) or "unresolvable"
    if reason is not None:
        log.info("kiwix: skipping metalink mirror %s: %s", url, reason)
        return False
    return True


async def enqueue(
    sdk: PluginSDK, *, url: str, book_name: str, title: str,
    size_bytes: int,
) -> dict[str, Any]:
    """Queue one archive. Refuses a URL the configured library doesn't
    offer, duplicates (same book pending/active/done) and disk-guard
    violations UP FRONT so the dashboard hears 'no' immediately, not
    after a tick. A refused URL carries ``status`` 400."""
    refusal = await check_download_url(sdk, url, book_name)
    if refusal is not None:
        log.warning("kiwix: refused download for %s: %s", book_name, refusal)
        return {"ok": False, "error": refusal, "status": 400}
    root = provision.ensure_zim_dir(sdk.config.zim_dir)
    free = shutil.disk_usage(root).free
    needed = int(size_bytes * float(sdk.config.download_min_free_ratio))
    if size_bytes and free < needed:
        return {
            "ok": False,
            "error": (
                f"not enough disk: archive needs ~{needed // 2**30} GiB "
                f"headroom, {free // 2**30} GiB free"
            ),
        }
    dest = dest_filename(url, book_name)
    async with sdk.db.session_scope() as s:
        dup = (
            await s.execute(
                text(
                    f"SELECT id FROM {SCHEMA}.kiwix_downloads "
                    "WHERE book_name = :b AND status IN "
                    "('pending', 'active', 'done') LIMIT 1"
                ),
                {"b": book_name},
            )
        ).first()
        if dup:
            return {"ok": False, "error": f"{book_name} is already queued or downloaded"}
        row = (
            await s.execute(
                text(
                    f"""
                    INSERT INTO {SCHEMA}.kiwix_downloads
                        (url, book_name, title, dest_filename, total_bytes)
                    VALUES (:url, :book, :title, :dest, :total)
                    RETURNING id
                    """
                ),
                {"url": url, "book": book_name, "title": title,
                 "dest": dest, "total": int(size_bytes)},
            )
        ).first()
        await sdk.realtime.notify(s, "downloads_changed", "queued")
    return {"ok": True, "id": int(row[0])}


async def retry(sdk: PluginSDK, download_id: int) -> dict[str, Any]:
    """Queue a FAILED download again, as the same row: the same checks as
    :func:`enqueue` (the library still offers that URL, disk headroom, not
    already queued or downloaded under another row), then back to
    ``pending``. A partial file it left is resumed. ``status`` 404 when
    there is no failed row with that id."""
    async with sdk.db.session_scope() as s:
        row = (
            await s.execute(
                text(
                    f"SELECT url, book_name, total_bytes FROM {SCHEMA}.kiwix_downloads "
                    "WHERE id = :id AND status = 'failed'"
                ),
                {"id": download_id},
            )
        ).mappings().first()
    if row is None:
        return {"ok": False, "error": "no failed download with that id", "status": 404}
    refusal = await check_download_url(sdk, row["url"], row["book_name"])
    if refusal is not None:
        return {"ok": False, "status": 400,
                "error": f"{refusal} (the library may have a newer edition: get it again from the catalog)"}
    root = provision.ensure_zim_dir(sdk.config.zim_dir)
    size = int(row["total_bytes"] or 0)
    needed = int(size * float(sdk.config.download_min_free_ratio))
    free = shutil.disk_usage(root).free
    if size and free < needed:
        return {"ok": False, "error": (
            f"not enough disk: archive needs ~{needed // 2**30} GiB "
            f"headroom, {free // 2**30} GiB free")}
    async with sdk.db.session_scope() as s:
        dup = (
            await s.execute(
                text(
                    f"SELECT id FROM {SCHEMA}.kiwix_downloads "
                    "WHERE book_name = :b AND id <> :id AND status IN "
                    "('pending', 'active', 'done') LIMIT 1"
                ),
                {"b": row["book_name"], "id": download_id},
            )
        ).first()
        if dup:
            return {"ok": False, "error": f"{row['book_name']} is already queued or downloaded"}
        result = await s.execute(
            text(
                f"UPDATE {SCHEMA}.kiwix_downloads "
                "SET status = 'pending', error = NULL, updated_at = NOW() "
                "WHERE id = :id AND status = 'failed'"
            ),
            {"id": download_id},
        )
        if not result.rowcount:
            return {"ok": False, "error": "no failed download with that id", "status": 404}
        await sdk.realtime.notify(s, "downloads_changed", "retried")
    return {"ok": True, "id": download_id}


async def cancel(sdk: PluginSDK, download_id: int) -> bool:
    async with sdk.db.session_scope() as s:
        result = await s.execute(
            text(
                f"UPDATE {SCHEMA}.kiwix_downloads "
                "SET status = 'cancelled', updated_at = NOW() "
                "WHERE id = :id AND status IN ('pending', 'active')"
            ),
            {"id": download_id},
        )
        cancelled = (result.rowcount or 0) > 0
        if cancelled:
            await sdk.realtime.notify(s, "downloads_changed", "cancelled")
    return cancelled


async def _set(sdk: PluginSDK, download_id: int, fields: dict[str, Any],
               *, notify: str | None) -> None:
    sets = ", ".join(f"{k} = :{k}" for k in fields)
    async with sdk.db.session_scope() as s:
        await s.execute(
            text(
                f"UPDATE {SCHEMA}.kiwix_downloads SET {sets}, "
                "updated_at = NOW() WHERE id = :id"
            ),
            {**fields, "id": download_id},
        )
        if notify:
            await sdk.realtime.notify(s, "downloads_changed", notify)


def slots(sdk: PluginSDK) -> int:
    """"Downloads at once", held to 1-3."""
    try:
        n = int(getattr(sdk.config, "downloads_at_once", 2))
    except (TypeError, ValueError):
        n = 2
    return max(1, min(DOWNLOADS_AT_ONCE_MAX, n))


async def heartbeat(sdk: PluginSDK, ids: list[int]) -> None:
    """Keep this process's claims alive (the worker, every tick)."""
    if not ids:
        return
    async with sdk.db.session_scope() as s:
        await s.execute(
            text(
                f"UPDATE {SCHEMA}.kiwix_downloads SET heartbeat_at = NOW() "
                "WHERE id = ANY(:ids) AND claimed_by = :me AND status = 'active'"
            ),
            {"ids": list(ids), "me": RUN_ID},
        )


async def release(sdk: PluginSDK, download_id: int) -> None:
    """Hand a row this process was running back to the queue (the worker
    is stopping): it resumes from its .part on the next start."""
    async with sdk.db.session_scope() as s:
        result = await s.execute(
            text(
                f"UPDATE {SCHEMA}.kiwix_downloads SET status = 'pending', "
                "claimed_by = NULL, updated_at = NOW() "
                "WHERE id = :id AND claimed_by = :me AND status = 'active'"
            ),
            {"id": download_id, "me": RUN_ID},
        )
        if result.rowcount:
            await sdk.realtime.notify(s, "downloads_changed", "released")


async def _ownership(sdk: PluginSDK, download_id: int) -> str:
    """``mine`` while this process runs the row, ``cancelled`` when the
    person cancelled it, else ``lost`` (reclaimed, retried, gone)."""
    async with sdk.db.session_scope() as s:
        row = (
            await s.execute(
                text(f"SELECT status, claimed_by FROM {SCHEMA}.kiwix_downloads "
                     "WHERE id = :id"),
                {"id": download_id},
            )
        ).first()
    if row is None:
        return "lost"
    if row[0] == "cancelled":
        return "cancelled"
    return "mine" if row[0] == "active" and row[1] == RUN_ID else "lost"


def _gib(n: int) -> str:
    return f"{n / 2**30:.1f} GiB"


async def _status_of(sdk: PluginSDK, download_id: int) -> str | None:
    async with sdk.db.session_scope() as s:
        row = (
            await s.execute(
                text(f"SELECT status FROM {SCHEMA}.kiwix_downloads WHERE id = :id"),
                {"id": download_id},
            )
        ).first()
        return row[0] if row else None


async def claim_next(sdk: PluginSDK) -> dict[str, Any] | None:
    """The next download for this process (module docstring): the
    smallest pending row whose bytes fit beside what the running ones
    still have to write. A row that doesn't fit fails with the reason and
    the next is tried. None = nothing to start."""
    root = provision.ensure_zim_dir(sdk.config.zim_dir)
    ratio = float(sdk.config.download_min_free_ratio)
    async with sdk.db.session_scope() as s:
        stale = await s.execute(
            text(
                f"UPDATE {SCHEMA}.kiwix_downloads "
                "SET status = 'pending', claimed_by = NULL, updated_at = NOW() "
                "WHERE status = 'active' AND "
                "COALESCE(heartbeat_at, updated_at) < NOW() - :stale * interval '1 second'"
            ),
            {"stale": CLAIM_STALE_SEC},
        )
        if stale.rowcount:
            log.info("kiwix: %d download(s) left by a stopped process go back "
                     "to the queue", stale.rowcount)
            await sdk.realtime.notify(s, "downloads_changed", "requeued")
    for _ in range(25):                       # refused rows are skipped, bounded
        async with sdk.db.session_scope() as s:
            row = (
                await s.execute(
                    text(
                        f"""
                        SELECT id, url, book_name, dest_filename,
                               total_bytes, downloaded_bytes
                        FROM {SCHEMA}.kiwix_downloads
                        WHERE status = 'pending'
                        ORDER BY (total_bytes <= 0), total_bytes, id
                        LIMIT 1 FOR UPDATE SKIP LOCKED
                        """
                    )
                )
            ).mappings().first()
            if row is None:
                return None
            running = (
                await s.execute(
                    text(
                        f"SELECT COALESCE(SUM(GREATEST(total_bytes - downloaded_bytes, 0)), 0) "
                        f"FROM {SCHEMA}.kiwix_downloads WHERE status = 'active'"
                    )
                )
            ).scalar_one()
            dest = row["dest_filename"] or ""
            part = root / provision.INCOMING_DIRNAME / f"{dest}.part"
            have = part.stat().st_size if DEST_RE.fullmatch(dest) and part.exists() else 0
            mine = max(int(row["total_bytes"] or 0) - have, 0)
            needed = int((int(running) + mine) * ratio)
            free = shutil.disk_usage(root).free
            if mine and free < needed:
                reason = (
                    f"not enough disk to start this: it needs about {_gib(mine)} more"
                    + (f" and the downloads running now about {_gib(int(running))}"
                       if running else "")
                    + f" (with the safety margin {_gib(needed)}), and {_gib(free)} "
                    "is free. Free some space, then retry"
                )
                await s.execute(
                    text(f"UPDATE {SCHEMA}.kiwix_downloads SET status = 'failed', "
                         "error = :e, updated_at = NOW() WHERE id = :id"),
                    {"e": reason, "id": row["id"]},
                )
                await sdk.realtime.notify(s, "downloads_changed", "failed")
                log.info("kiwix: not starting %s: %s", row["book_name"], reason)
                continue
            await s.execute(
                text(f"UPDATE {SCHEMA}.kiwix_downloads SET status = 'active', "
                     "claimed_by = :me, heartbeat_at = NOW(), updated_at = NOW() "
                     "WHERE id = :id"),
                {"me": RUN_ID, "id": row["id"]},
            )
            await sdk.realtime.notify(s, "downloads_changed", "started")
            return dict(row)
    return None


def _size_cap(sdk: PluginSDK, total: int | None) -> int:
    """How many bytes this transfer may write before it is stopped: a
    little over the declared size, or the configured ceiling when the
    host declared nothing."""
    if total:
        return int(total * SIZE_SLACK) + _CHUNK
    return int(float(sdk.config.download_max_gb) * 2**30)


def _not_a_zim(resp: Any) -> str:
    kind = (resp.headers.get("content-type") or "unknown").split(";")[0]
    return (
        f"the archive host answered with {kind}, not a ZIM archive — "
        f"nothing was installed"
    )


def _require_zim(part: Path) -> None:
    """Refuse to install a finished file that is not a ZIM archive."""
    with open(part, "rb") as fh:
        head = fh.read(len(ZIM_MAGIC))
    if head != ZIM_MAGIC:
        part.unlink(missing_ok=True)
        raise RuntimeError(
            "the downloaded file is not a ZIM archive — nothing was installed"
        )


async def resolve_archive(sdk: PluginSDK, url: str) -> ArchiveSource:
    """Where the archive bytes come from. A library link points at a
    ``.meta4`` metalink describing the archive; it is read whole (bounded
    by METALINK_MAX_BYTES, never cut short). Mirrors on the metalink's own
    host come first. Other mirrors are used only with a trusted SHA-256
    (the finished file is checked against it) and only over https to a
    public address: the metalink's own, or else the library's ``.sha256``
    file beside the archive. The description itself is read from its own
    host only: whoever serves it chooses the checksum and the mirrors.

    A link that is not a metalink needs the ``.sha256`` file beside it (the
    same host, https); without one it is refused. The one exception is a
    plain-http library on the house network (only allowed when the
    configured library itself is http, ``check_download_url``): it can
    offer no https checksum, so its bytes are taken from that host only,
    never from wherever it redirects (``run_one``; R7-KIWIX-3, delta
    item 5)."""
    timeout = float(sdk.config.download_timeout_sec)
    if not url_basename(url).lower().endswith(METALINK_SUFFIXES):
        if not url.lower().startswith("https://"):
            return ArchiveSource(urls=(url,))
        async with sdk.http.client(timeout=timeout) as client:
            sha256 = await _sidecar_sha256(client, url)
        if sha256 is None:
            raise RuntimeError(
                f"{_host(url)} published no checksum beside {url_basename(url)}, so "
                "Domovoi won't install it unchecked. Download it yourself and drop "
                "it into the archive folder"
            )
        return ArchiveSource(urls=(url,), sha256=sha256)
    async with sdk.http.client(timeout=timeout) as client:
        # Read a piece at a time and refused past the cap (R7-KIWIX-10);
        # from the description's own host only (delta item 5).
        status, body = await _fetch_small(client, url, METALINK_MAX_BYTES,
                                          same_origin_only=True)
        if status != 200:
            raise RuntimeError(
                f"the library answered HTTP {status} for the download "
                "description — nothing was downloaded; try again later"
            )
        if body is None:
            raise RuntimeError(
                "the library's download description is larger than "
                f"{METALINK_MAX_BYTES // 2**20} MB — refusing to read it; nothing "
                "was downloaded"
            )
        try:
            meta = parse_metalink(body)
        except ValueError as e:
            raise RuntimeError(
                "the library's download description couldn't be read — "
                "nothing was downloaded; try again later"
            ) from e
        sha256, size = meta.sha256, meta.size
        if sha256 is None:
            sha256 = await _sidecar_sha256(client, url)
    wanted = origin_of(url)
    offered = list(meta.urls)
    same_host = [u for u in offered if origin_of(u) == wanted]
    mirrors: list[str] = []
    if sha256 is not None:
        for candidate in offered:
            if candidate not in same_host and await _mirror_is_fetchable(candidate):
                mirrors.append(candidate)
    urls = tuple(same_host + mirrors)
    if not urls:
        if sha256 is None:
            archive_url = _archive_url_of(url)
            raise RuntimeError(
                "the library published no checksum for this archive, so "
                "Domovoi won't take it from a mirror it can't check. "
                f"Download {url_basename(archive_url)} yourself ({archive_url}) "
                "and drop it into the archive folder"
            )
        raise RuntimeError(
            "the download description offered no mirror Domovoi can fetch "
            "(https, on the internet) — refusing to guess"
        )
    log.info("kiwix: metalink offers %d source(s), first %s%s", len(urls),
             urls[0], " (sha-256 checked)" if sha256 else "")
    return ArchiveSource(urls=urls, sha256=sha256, size=size)


async def resolve_archive_url(sdk: PluginSDK, url: str) -> str:
    """The first URL :func:`resolve_archive` offers."""
    return (await resolve_archive(sdk, url)).urls[0]


def _sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(_CHUNK), b""):
            digest.update(block)
    return digest.hexdigest()


async def _require_checksum(part: Path, source: ArchiveSource) -> None:
    """Refuse a finished file whose size or SHA-256 is not the one the
    library's metalink states (nothing is installed)."""
    got_size = part.stat().st_size
    if source.size is not None and got_size != source.size:
        part.unlink(missing_ok=True)
        raise RuntimeError(
            f"the archive is {got_size} bytes, the library says {source.size} — "
            "nothing was installed"
        )
    if source.sha256 is not None:
        got = await asyncio.to_thread(_sha256_of, part)
        if got != source.sha256:
            part.unlink(missing_ok=True)
            raise RuntimeError(
                "the archive does not match the library's checksum — "
                "nothing was installed"
            )


def _host(url: str) -> str:
    o = origin_of(url)
    return o[1] if o else url[:60]


async def run_one(sdk: PluginSDK, job: dict[str, Any]) -> None:
    """Stream one claimed download to its .part file (resuming when the
    partial exists), verify it is a ZIM archive, then move it into the
    archive folder. Failures land on the row; the .part survives for the
    next attempt's Range resume unless what arrived was not an archive."""
    root = provision.ensure_zim_dir(sdk.config.zim_dir)
    dest = job["dest_filename"]
    if not DEST_RE.fullmatch(dest or ""):
        await _set(
            sdk, job["id"],
            {"status": "failed",
             "error": f"unusable destination filename {dest!r}"},
            notify="failed",
        )
        return
    part = root / provision.INCOMING_DIRNAME / f"{dest}.part"
    final = root / dest
    offset = part.stat().st_size if part.exists() else 0

    headers = {"Range": f"bytes={offset}-"} if offset else {}
    done_bytes = offset
    total = int(job["total_bytes"]) or None
    next_report = done_bytes
    cap = _size_cap(sdk, total)

    try:
        source = await resolve_archive(sdk, job["url"])
        if source.size and not total:
            total = source.size
            cap = _size_cap(sdk, total)
        async with sdk.http.client(
            timeout=float(sdk.config.download_timeout_sec)
        ) as client:
            # A mirror that is down or refuses is skipped before any byte
            # is written; the next one the metalink lists is tried.
            opened = None
            refusals: list[str] = []
            for url in source.urls:
                try:
                    # Every redirect checked (R7-KIWIX-2); bytes no
                    # checksum will vouch for only from the host itself.
                    entered = await _open_get(
                        client, url, headers=headers,
                        same_origin_only=source.sha256 is None,
                    )
                except Exception as e:  # noqa: BLE001 — try the next mirror
                    refusals.append(f"{_host(url)}: {e}")
                    continue
                status = entered.response.status_code
                if status not in (200, 206):
                    refusals.append(f"HTTP {status} from {_host(url)}")
                    await entered.close()
                    continue
                opened = entered
                break
            if opened is None:
                raise RuntimeError(
                    "no archive host answered — " + "; ".join(refusals)[:300]
                )
            async with opened as resp:
                if resp.status_code == 200 and offset:
                    # Server ignored the Range — start over.
                    offset = 0
                    done_bytes = 0
                    part.unlink(missing_ok=True)
                if total is None:
                    length = resp.headers.get("content-length")
                    total = (int(length) + offset) if length else None
                    cap = _size_cap(sdk, total)

                mode = "ab" if offset else "wb"
                first = offset == 0
                with open(part, mode) as fh:
                    async for chunk in resp.aiter_bytes(_CHUNK):
                        if first:
                            first = False
                            if not chunk.startswith(ZIM_MAGIC):
                                fh.close()
                                part.unlink(missing_ok=True)
                                raise RuntimeError(_not_a_zim(resp))
                        fh.write(chunk)
                        done_bytes += len(chunk)
                        if done_bytes > cap:
                            fh.close()
                            part.unlink(missing_ok=True)
                            raise RuntimeError(
                                f"transfer passed {cap} bytes — stopped"
                            )
                        if total and done_bytes >= next_report:
                            await _set(
                                sdk, job["id"],
                                {"downloaded_bytes": done_bytes,
                                 "total_bytes": total},
                                notify="progress",
                            )
                            next_report = done_bytes + int(total * _PROGRESS_STEP)
                            # Cooperative cancel, and still ours: one row
                            # read per percent.
                            owner = await _ownership(sdk, job["id"])
                            if owner == "cancelled":
                                fh.close()    # Windows can't delete an open file
                                part.unlink(missing_ok=True)
                                log.info("kiwix: download %s cancelled", job["book_name"])
                                return
                            if owner == "lost":
                                log.warning("kiwix: download %s is no longer this "
                                            "process's; stopping", job["book_name"])
                                return
        _require_zim(part)
        await _require_checksum(part, source)
        part.replace(final)
        await _set(
            sdk, job["id"],
            {"status": "done", "downloaded_bytes": done_bytes,
             "total_bytes": total or done_bytes, "error": None},
            notify="done",
        )
        log.info("kiwix: downloaded %s (%.1f GiB) — the watchdog will "
                 "serve it within a tick", job["book_name"],
                 done_bytes / 2**30)
    except Exception as e:  # noqa: BLE001 — failures land on the row
        msg = str(e)[:400]
        log.warning("kiwix: download %s failed: %s", job["book_name"], msg)
        await _set(
            sdk, job["id"],
            {"status": "failed", "error": msg, "downloaded_bytes": done_bytes},
            notify="failed",
        )


class _Entered:
    """``async with`` over a stream context that is already entered:
    hands back the response it produced and exits the original on the
    way out."""

    def __init__(self, cm: Any, resp: Any) -> None:
        self._cm = cm
        self._resp = resp

    @property
    def response(self) -> Any:
        return self._resp

    async def close(self) -> None:
        await self.__aexit__(None, None, None)

    async def __aenter__(self) -> Any:
        return self._resp

    async def __aexit__(self, *exc: Any) -> Any:
        if self._cm is None:        # a whole answer (a canned test double)
            return False
        return await self._cm.__aexit__(*exc)
