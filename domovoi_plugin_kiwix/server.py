"""Server-state orchestration — the one place that writes ``kiwix_server``
(and syncs ``kiwix_zims``). The jellyfin-blueprint port: settings vs
docker vs the live server meet in one singleton row; ``reconcile``
converges docker (ZIM set included, via the signature), ``probe_and_update``
observes over HTTP and NOTIFYs only when dashboard-visible fields
change; ``desired_state`` makes a deliberate stop stick.

Kiwix-specific pieces: the probe is ``/catalog/v2/entries?count=0``
(cheap, public API, returns the book count — which doubles as the
Library tab's headline number), and a successful probe triggers a
catalog sync into ``kiwix_zims`` whenever the book count moved.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import text

from domovoi.sdk import PluginSDK

from domovoi_plugin_kiwix import SCHEMA, names, provision
from domovoi_plugin_kiwix.client import KiwixClient
from domovoi_plugin_kiwix.public import WAITING_PREFIX

log = logging.getLogger(__name__)

# Observed-status vocabulary — same open set as the sibling plugins:
# online | starting | offline | stopped | missing | error | unknown.

#: What a not-yet-settled name says (the rest of the line is for admins:
#: ``public.household_server`` hides it from the household).
WAITING = WAITING_PREFIX

_VISIBLE_FIELDS = (
    "managed", "desired_state", "status", "container_state",
    "container_name", "image_tag", "http_port", "external_url",
    "book_count", "last_error",
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _internet_turned_off(sdk: PluginSDK) -> bool:
    """The household answered "never" (SDK 1.4; ``catalog.internet_turned_off``
    asks the same). An older core has no answer: the start may pull."""
    conn = getattr(sdk, "connectivity", None)
    return getattr(conn, "reason", None) == "turned_off"


def probe_base_url(sdk: PluginSDK) -> str | None:
    cfg = sdk.config
    if cfg.manage_server:
        return f"http://127.0.0.1:{int(cfg.http_port)}"
    url = (cfg.external_url or "").strip().rstrip("/")
    return url or None


def archive_folder(sdk: PluginSDK) -> str:
    """The "Archive folder" setting as the Domovoi server sees it (``~``
    expanded): what the Library tab tells you to drop .zim files into."""
    return str(Path(str(sdk.config.zim_dir)).expanduser())


def local_client(sdk: PluginSDK) -> KiwixClient | None:
    base = probe_base_url(sdk)
    if base is None:
        return None
    return KiwixClient(
        sdk.http.client, base, timeout=float(sdk.config.probe_timeout_sec)
    )


# ─── row access ───────────────────────────────────────────────────────────

async def ensure_row(sdk: PluginSDK) -> None:
    async with sdk.db.session_scope() as s:
        await s.execute(
            text(
                f"INSERT INTO {SCHEMA}.kiwix_server (id) "
                "VALUES (1) ON CONFLICT (id) DO NOTHING"
            )
        )


async def read_row(sdk: PluginSDK) -> dict[str, Any] | None:
    async with sdk.db.session_scope() as s:
        row = (
            await s.execute(
                text(f"SELECT * FROM {SCHEMA}.kiwix_server WHERE id = 1")
            )
        ).mappings().first()
        return dict(row) if row else None


async def set_desired_state(sdk: PluginSDK, state: str) -> None:
    assert state in ("running", "stopped")
    async with sdk.db.session_scope() as s:
        await s.execute(
            text(
                f"UPDATE {SCHEMA}.kiwix_server "
                "SET desired_state = :st, updated_at = NOW() WHERE id = 1"
            ),
            {"st": state},
        )
        await sdk.realtime.notify(s, "server_changed", f"desired_{state}")


async def _update_row(
    sdk: PluginSDK, fields: dict[str, Any], *, notify_reason: str | None
) -> None:
    if not fields:
        return
    sets = ", ".join(f"{k} = :{k}" for k in fields)
    async with sdk.db.session_scope() as s:
        await s.execute(
            text(
                f"UPDATE {SCHEMA}.kiwix_server "
                f"SET {sets}, updated_at = NOW() WHERE id = 1"
            ),
            fields,
        )
        if notify_reason:
            await sdk.realtime.notify(s, "server_changed", notify_reason)


# ─── converge docker toward settings ─────────────────────────────────────

# ─── what the core's container guard is told (SDK 1.5, guard.py) ──────────
#
# A new archive changes the container's shape and reconcile recreates it
# (rm + run); the guard must not read that as the container going missing,
# so reconcile says when it is working, and whether it has finished once
# since this process started.
_RECONCILING = 0
#: Why the last pass left the server alone (another house's claim), or None.
_REFUSED: str | None = None


def refused() -> str | None:
    return _REFUSED
_CONVERGED_ONCE = False


def reconciling() -> bool:
    """A reconcile is running right now."""
    return _RECONCILING > 0


def converged_once() -> bool:
    """A reconcile has finished since this process started."""
    return _CONVERGED_ONCE


# ─── uninstall (SDK 1.22, uninstall.py) ──────────────────────────────────
#
# Once the uninstall hook starts, nothing here may bring the server back:
# a reconcile is a no-op, a background refresh is not started, and the
# ones already running are cancelled (uninstall.py waits for them first,
# then removes the container). The flag lives for the process: a
# reinstall of the same plugin loads at the next restart, and a live
# register() clears it.
_UNINSTALLING = False
# Background refreshes (refresh_soon) still running, and the tasks inside
# a reconcile right now: what the uninstall hook waits for or cancels.
_BACKGROUND: set[asyncio.Task] = set()
_IN_RECONCILE: set[asyncio.Task] = set()


def begin_uninstall() -> None:
    """The plugin is being uninstalled: stop converging for good."""
    global _UNINSTALLING
    _UNINSTALLING = True


def end_uninstall() -> None:
    """A live register(): the plugin runs again (core.register)."""
    global _UNINSTALLING
    _UNINSTALLING = False


def uninstalling() -> bool:
    return _UNINSTALLING


async def settle(timeout: float) -> None:
    """Make sure no reconcile is running or can start (uninstall.py).

    Background refreshes are cancelled at once (each docker call they make
    is killed with them, provision._run_docker). A reconcile from anywhere
    else (a startup pass, a page refresh already in) gets ``timeout``
    seconds to finish, since it sees the flag before the step that creates
    or starts the container; one still running then is cancelled."""
    begin_uninstall()
    me = asyncio.current_task()
    pending = {t for t in _BACKGROUND if t is not me and not t.done()}
    for t in pending:
        t.cancel()
    if pending:
        await asyncio.wait(pending, timeout=5.0)
    running = {t for t in _IN_RECONCILE if t is not me and not t.done()}
    if running:
        _done, still = await asyncio.wait(running, timeout=timeout)
        for t in still:
            t.cancel()
        if still:
            await asyncio.wait(still, timeout=5.0)
            log.warning("kiwix: a reconcile was still running at uninstall; cancelled it")


async def reconcile(sdk: PluginSDK) -> str:
    """created | started | recreated | stopped | ok | unmanaged |
    no-docker | error | uninstalling. Never raises."""
    global _RECONCILING, _CONVERGED_ONCE
    if _UNINSTALLING:
        return "uninstalling"
    me = asyncio.current_task()
    if me is not None:
        _IN_RECONCILE.add(me)
    _RECONCILING += 1
    try:
        return await _reconcile(sdk)
    finally:
        _RECONCILING -= 1
        _CONVERGED_ONCE = True
        if me is not None:
            _IN_RECONCILE.discard(me)


async def _reconcile(sdk: PluginSDK) -> str:
    global _REFUSED
    cfg = sdk.config
    row = await read_row(sdk)
    if row is None:
        await ensure_row(sdk)
        row = await read_row(sdk)
        if row is None:  # pragma: no cover
            return "error"

    if not cfg.manage_server:
        changed = row["managed"] or row["external_url"] != probe_base_url(sdk)
        await _update_row(
            sdk,
            {"managed": False, "external_url": probe_base_url(sdk),
             "archive_folder": None, "last_error": None},
            notify_reason="unmanaged" if changed else None,
        )
        return "unmanaged"

    if not provision.docker_available():
        msg = "docker CLI not found on PATH — cannot manage the Kiwix container"
        if row["last_error"] != msg:
            log.warning("kiwix: %s", msg)
        await _update_row(
            sdk,
            {"managed": True, "status": "error", "last_error": msg},
            notify_reason="no-docker" if row["last_error"] != msg else None,
        )
        return "no-docker"

    # This house's name for the server (SDK 1.27, names.py): decided once,
    # before anything is created, stopped or reconciled. Not settled yet
    # (the house's identity unknown at boot, Docker not answering): nothing
    # is touched, and the next pass tries again.
    try:
        name = await names.ensure(sdk, row)
        # Before anything is stopped, removed, replaced or started: the
        # server under this name must be this house's (names.guard).
        await names.guard(name)
        labels = names.labels(name)
        _REFUSED = None
    except names.ClaimedElsewhere as e:
        _REFUSED = str(e)
        msg = str(e)
        log.warning("kiwix: %s", msg)
        await _update_row(
            sdk, {"managed": True, "status": "error", "last_error": msg},
            notify_reason="claimed_elsewhere" if row["last_error"] != msg else None,
        )
        return "refused"
    except names.NotSettled as e:
        msg = f"{WAITING}: {e}"
        await _update_row(
            sdk, {"managed": True, "last_error": msg},
            notify_reason="names_waiting" if row["last_error"] != msg else None,
        )
        return "waiting"
    try:
        provision.ensure_zim_dir(cfg.zim_dir)

        # No archives yet = a normal fresh state, not a crash loop:
        # kiwix-serve refuses to start with zero ZIMs, so the container
        # stays absent and the row says why. The first drop/download
        # changes the signature and brings it up.
        if row["desired_state"] == "running" and not provision.zim_set(cfg.zim_dir):
            state = await provision.container_state(name)
            if state is not None:
                await provision.remove_container(name)
            changed = row["status"] != "no_archives"
            await _update_row(
                sdk,
                {"managed": True, "container_name": name,
                 "archive_folder": archive_folder(sdk),
                 "status": "no_archives", "last_error": None},
                notify_reason="no_archives" if changed else None,
            )
            return "no-zims"

        if row["desired_state"] == "stopped":
            state = await provision.container_state(name)
            action = "ok"
            if state is not None and state[0] == "running":
                await provision.stop_container(name)
                action = "stopped"
                log.info("kiwix: stopped container %s (desired_state)", name)
            await _update_row(
                sdk, {"managed": True, "container_name": name,
                      "archive_folder": archive_folder(sdk),
                      "last_error": None},
                notify_reason=None,
            )
            return action

        if _UNINSTALLING:
            # Seen before the step that creates or starts the container.
            return "uninstalling"
        action, sig = await provision.ensure_container(
            name=name,
            image=str(cfg.image_tag),
            http_port=int(cfg.http_port),
            zim_dir=str(cfg.zim_dir),
            applied_signature=row["zims_signature"],
            memory_mb=provision.memory_limit(getattr(cfg, "server_memory_mb", 0)),
            # Internet "never": Docker may not pull the image (R7-KIWIX-12).
            pull_never=_internet_turned_off(sdk),
            labels=labels,
        )
        await _update_row(
            sdk,
            {
                "managed": True,
                "container_name": name,
                "image_tag": str(cfg.image_tag),
                "http_port": int(cfg.http_port),
                "external_url": None,
                "archive_folder": archive_folder(sdk),
                "zims_signature": sig,
                "last_error": None,
            },
            notify_reason=None if action == "ok" else f"container_{action}",
        )
        if action != "ok":
            log.info("kiwix: container %s -> %s", name, action)
        return action
    except Exception as e:  # noqa: BLE001 — reconcile must never kill a tick
        msg = (await _port_held_by_old_server(cfg, name, e)) or str(e)[:500]
        log.warning("kiwix: reconcile failed: %s", msg)
        await _update_row(
            sdk,
            {"status": "error", "last_error": msg},
            notify_reason="reconcile_error" if row["last_error"] != msg else None,
        )
        return "error"


_PORT_BUSY = ("port is already allocated", "address already in use", "ports are not available")


async def _port_held_by_old_server(cfg: Any, name: str, err: Exception) -> str | None:
    """The new server can't take its port because an older server under the
    bare name still holds it (this house didn't recognise it as its own, or
    another house's): say so in plain words, with the two ways out."""
    if not any(s in str(err).lower() for s in _PORT_BUSY):
        return None
    old = str(cfg.container_name)
    if name == old or not names.supported():
        return None
    try:
        there = await provision.container_state(old)
    except Exception:  # noqa: BLE001 — only an explanation: the error stands
        return None
    if there is None:
        return None
    return (
        f"The Kiwix server can't start because port {int(cfg.http_port)} is held by an "
        f"older container, '{old}', that this house did not recognise as its own. If it "
        f"is this house's own server, remove it by hand (docker rm -f {old}) and the "
        "server starts by itself; if it belongs to another Domovoi house, give this "
        "house's server a different HTTP port in the settings.")


# ─── observe the live server ──────────────────────────────────────────────

def _classify_unanswered(
    *,
    managed: bool,
    has_target: bool,
    desired_state: str,
    docker_state: tuple[str, datetime | None] | None,
    grace_sec: float,
) -> str:
    if not managed:
        return "offline" if has_target else "unknown"
    if docker_state is None:
        return "missing" if desired_state == "running" else "stopped"
    status, started_at = docker_state
    if status != "running":
        return "stopped"
    if started_at is not None and (_now() - started_at).total_seconds() < grace_sec:
        return "starting"
    return "offline"


async def probe_and_update(sdk: PluginSDK) -> dict[str, Any] | None:
    cfg = sdk.config
    row = await read_row(sdk)
    if row is None:
        return None

    client = local_client(sdk)
    book_count = await client.total_books() if client else None

    docker_state = None
    docker_unknown = False
    if cfg.manage_server and provision.docker_available():
        try:
            # This house's name for it (names.py); nothing of this house's
            # runs before that is settled.
            docker_state = await provision.container_state(
                names.container_name(str(cfg.container_name)))
        except names.NotSettled:
            docker_state = None
        except provision.DockerUnanswered:
            docker_unknown = True       # Docker didn't answer: not "no container"

    fields: dict[str, Any] = {
        "container_state": docker_state[0] if docker_state else None,
        "last_checked_at": _now(),
    }
    on_disk = (
        len(provision.zim_set(cfg.zim_dir))
        if book_count == 0 and cfg.manage_server else 0
    )
    if book_count == 0 and on_disk:
        # Answering, but it opened none of the archives in the folder:
        # -k skips one it can't read or that is damaged. That is not an
        # "online" library (1.1.1 said "online · 0 archives" here).
        fields["status"] = "error"
        fields["book_count"] = 0
        fields["last_error"] = (
            f"the Kiwix server opened none of the {on_disk} archive"
            f"{'s' if on_disk != 1 else ''} in {archive_folder(sdk)} "
            "(it can't read them, or they are damaged)"
        )
    elif book_count is not None:
        fields["status"] = "online"
        fields["book_count"] = book_count
        fields["last_online_at"] = _now()
        fields["last_error"] = None
    else:
        # No archives yet, unless the server was switched off on purpose:
        # then it reads "stopped" and offers start, because it will NOT
        # start by itself when the first archive arrives.
        if (cfg.manage_server and row["desired_state"] != "stopped"
                and not provision.zim_set(cfg.zim_dir)):
            fields["status"] = "no_archives"
        elif row["status"] == "error" and row["last_error"]:
            fields["status"] = "error"
        else:
            fields["status"] = _classify_unanswered(
                managed=bool(cfg.manage_server),
                has_target=probe_base_url(sdk) is not None,
                desired_state=row["desired_state"],
                docker_state=docker_state,
                grace_sec=float(cfg.start_wait_sec),
            ) if not docker_unknown else "unknown"

    changed = any(k in fields and fields[k] != row[k] for k in _VISIBLE_FIELDS)
    await _update_row(
        sdk, fields, notify_reason=f"status_{fields['status']}" if changed else None
    )

    # Catalog sync while the server answers: when its count moved, when
    # it is another server than the shelf was read from (another port or
    # address, or a recreated container), when the last read failed, and
    # while the shelf is empty but the server has books. A count that
    # stayed the same no longer hides a read that never happened
    # (Testing, Kiwix 1.4.5: the shelf stayed empty with the server
    # reporting one book, after a read against the old port).
    if book_count is not None:
        seen = _server_seen(sdk, docker_state, book_count)
        if (book_count != row["book_count"] or _SYNCED.get(_SYNC_KEY) != seen
                or (book_count > 0 and await _shelf_count(sdk) == 0)):
            if await sync_catalog(sdk) is None:
                _SYNCED.pop(_SYNC_KEY, None)        # read failed: again next probe
            else:
                _SYNCED[_SYNC_KEY] = seen
    return await read_row(sdk)


#: Which server the shelf (``kiwix_zims``) was last read from, as
#: :func:`_server_seen` describes it. In memory: after a restart the first
#: probe reads it again.
_SYNCED: dict[str, tuple[Any, ...]] = {}
_SYNC_KEY = "shelf"


def _server_seen(
    sdk: PluginSDK, docker_state: tuple[str, datetime | None] | None, book_count: int,
) -> tuple[Any, ...]:
    """The server a shelf read is about: its address, when its container
    started (a recreated container is another server, even on the same
    port) and how many books it said it had."""
    started = docker_state[1].isoformat() if docker_state and docker_state[1] else None
    return (probe_base_url(sdk), started, book_count)


async def _shelf_count(sdk: PluginSDK) -> int:
    async with sdk.db.session_scope() as s:
        return int((await s.execute(
            text(f"SELECT COUNT(*) FROM {SCHEMA}.kiwix_zims"))).scalar() or 0)


async def sync_catalog(sdk: PluginSDK) -> int | None:
    """Refresh ``kiwix_zims`` from the LOCAL server's catalog. Returns
    the number of books on the shelf, or None when the catalog couldn't
    be read (the shelf is left as it was)."""
    client = local_client(sdk)
    entries = await client.catalog_entries() if client else None
    if entries is None:
        return None
    async with sdk.db.session_scope() as s:
        names = [e.name for e in entries]
        if names:
            placeholders = ", ".join(f":n{i}" for i in range(len(names)))
            await s.execute(
                text(f"DELETE FROM {SCHEMA}.kiwix_zims "
                     f"WHERE name NOT IN ({placeholders})"),
                {f"n{i}": n for i, n in enumerate(names)},
            )
        else:
            await s.execute(text(f"DELETE FROM {SCHEMA}.kiwix_zims"))
        for e in entries:
            await s.execute(
                text(
                    f"""
                    INSERT INTO {SCHEMA}.kiwix_zims
                        (name, uuid, title, description, language, category,
                         tags, has_fts, size_bytes, article_count,
                         media_count, illustration_path, updated_at)
                    VALUES (:name, :uuid, :title, :description, :language,
                            :category, :tags, :has_fts, :size_bytes,
                            :article_count, :media_count, :illustration, NOW())
                    ON CONFLICT (name) DO UPDATE SET
                        uuid = :uuid, title = :title,
                        description = :description, language = :language,
                        category = :category, tags = :tags,
                        has_fts = :has_fts, size_bytes = :size_bytes,
                        article_count = :article_count,
                        media_count = :media_count,
                        illustration_path = :illustration, updated_at = NOW()
                    """
                ),
                {
                    "name": e.name, "uuid": e.uuid, "title": e.title,
                    "description": e.description, "language": e.language,
                    "category": e.category, "tags": ";".join(e.tags),
                    "has_fts": e.has_fts, "size_bytes": e.size_bytes,
                    "article_count": e.article_count,
                    "media_count": e.media_count,
                    "illustration": e.illustration_path,
                },
            )
        await sdk.realtime.notify(s, "server_changed", "zims_synced")
    log.info("kiwix: catalog synced (%d archives)", len(entries))
    return len(entries)


def _languages(value: str | None) -> tuple[str, ...]:
    """A catalog ``<language>`` ("eng" or "eng,fra,ara") as lowercase codes."""
    return tuple(
        part.strip().lower() for part in (value or "").split(",") if part.strip()
    )


def plan_searches(
    rows: list[tuple[str, str | None]], langs: list[str], max_books: int,
) -> list[list[str]]:
    """Turn catalog rows (``(uuid, language)``, biggest book first) into
    the /search calls to make, in order — each a list of book UUIDs.

    kiwix-serve answers HTTP 400 ("Two or more books in different
    languages would participate in search") when the books of one
    /search differ in language, so books are never mixed across
    languages:

    * single-language books in ``langs`` (empty = no filter) are
      grouped by language, one /search per group, the group holding the
      biggest book first, each group capped at ``max_books`` (kept <=
      the server's --searchLimit);
    * a book that lists several languages ("eng,fra,ara,...") is left
      out. It is not "English" just because it contains ``eng``, and
      kiwix-serve refuses it even as the ONLY book of a /search (checked
      against a live server: HTTP 400, same message), so there is no
      call that can search it. It stays reachable through the /suggest
      title fallback, which addresses books one at a time.
    """
    groups, _ = explain_books(
        [{"uuid": uuid, "language": language, "has_fts": True}
         for uuid, language in rows],
        langs, max_books,
    )
    return [[b["uuid"] for b in g["books"]] for g in groups]


def explain_books(
    rows: list[dict[str, Any]], langs: list[str], max_books: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``plan_searches`` with its reasons: the /search groups (``language``
    and ``books``, each book the row it came from) and every book left
    out, with why in plain words. Rows are biggest book first; the one
    place the grouping rules live (``plan_searches`` is built on it)."""
    groups: dict[str, list[dict[str, Any]]] = {}
    skipped: list[dict[str, Any]] = []

    def skip(row: dict[str, Any], reason: str) -> None:
        skipped.append({"name": row.get("name") or row.get("uuid") or "",
                        "title": row.get("title") or "", "reason": reason})

    for row in rows:
        codes = _languages(row.get("language"))
        if not row.get("has_fts", True):
            skip(row, "no full-text index")
            continue
        if not row.get("uuid"):
            skip(row, "no book id in the catalog")
            continue
        if len(codes) > 1:
            skip(row, "skipped: several languages")
            continue
        code = codes[0] if codes else ""
        if langs and code not in langs:
            skip(row, f"not in the search languages ({code or 'no language'})")
            continue
        groups.setdefault(code, []).append(row)
    out = []
    for code, books in groups.items():
        for row in books[max_books:]:
            skip(row, f"over search_max_books ({max_books})")
        out.append({"language": code, "books": books[:max_books]})
    return out, skipped


async def search_plan(sdk: PluginSDK) -> list[list[str]]:
    """The curated /search calls — book UUIDs (``books.id``; names are
    unreliable under ``-z``, see client.search): FTS-capable archives in
    the configured languages, biggest first, never mixing languages in
    one call (see ``plan_searches``). Empty = nothing searchable."""
    langs = list(_languages(str(sdk.config.search_langs)))
    async with sdk.db.session_scope() as s:
        rows = (
            await s.execute(
                text(
                    f"SELECT uuid, language FROM {SCHEMA}.kiwix_zims "
                    "WHERE has_fts AND uuid IS NOT NULL AND uuid != '' "
                    "ORDER BY size_bytes DESC"
                )
            )
        ).all()
    return plan_searches(
        [(r[0], r[1]) for r in rows], langs, int(sdk.config.search_max_books)
    )



async def describe_plan(
    sdk: PluginSDK, plan: list[list[str]],
) -> dict[str, Any]:
    """What a lookup's History row says about the books: each /search
    group of ``plan`` (its language and its books by name and title) and
    every book on the shelf that wasn't searched, with why. Read from
    ``kiwix_zims``; a book the shelf no longer knows keeps its id."""
    langs = list(_languages(str(sdk.config.search_langs)))
    async with sdk.db.session_scope() as s:
        rows = (
            await s.execute(
                text(
                    f"SELECT uuid, name, title, language, has_fts "
                    f"FROM {SCHEMA}.kiwix_zims ORDER BY size_bytes DESC"
                )
            )
        ).mappings().all()
    rows = [dict(r) for r in rows]
    by_uuid = {r["uuid"]: r for r in rows if r.get("uuid")}
    _, skipped = explain_books(rows, langs, int(sdk.config.search_max_books))
    groups = []
    for ids in plan:
        books = [
            {"uuid": u, "name": (by_uuid.get(u) or {}).get("name") or u,
             "title": (by_uuid.get(u) or {}).get("title") or ""}
            for u in ids
        ]
        codes = {_languages((by_uuid.get(u) or {}).get("language")) for u in ids}
        language = ",".join(sorted({c for t in codes for c in t}))
        groups.append({"language": language, "books": books, "outcome": None})
    return {"groups": groups, "skipped": skipped}


# ─── shared helpers ───────────────────────────────────────────────────────

# One refresh at a time: the watchdog's tick, the API's refresh_soon, a
# finished download and the page's refresh (with a first archive just
# dropped in) may all reconcile, and two at once would both `docker run`
# the same container name. Per event loop, so a test's fresh loop never
# meets a lock bound to an old one.
_REFRESH_LOCK: asyncio.Lock | None = None
_REFRESH_LOCK_LOOP: asyncio.AbstractEventLoop | None = None


def _refresh_lock() -> asyncio.Lock:
    global _REFRESH_LOCK, _REFRESH_LOCK_LOOP
    loop = asyncio.get_running_loop()
    if _REFRESH_LOCK is None or _REFRESH_LOCK_LOOP is not loop:
        _REFRESH_LOCK, _REFRESH_LOCK_LOOP = asyncio.Lock(), loop
    return _REFRESH_LOCK


async def refresh(sdk: PluginSDK) -> dict[str, Any] | None:
    """reconcile + probe. Nothing once the plugin is being uninstalled."""
    if _UNINSTALLING:
        return None
    async with _refresh_lock():
        await reconcile(sdk)
        return await probe_and_update(sdk)


# The probe in flight (R7-KIWIX-8): /probe is a household action that runs
# the docker CLI, so callers that arrive while one runs share its answer
# instead of each starting another docker process.
_PROBE_TASK: asyncio.Task | None = None


async def check_now(sdk: PluginSDK) -> dict[str, Any] | None:
    """The page's refresh (``/probe``): observe the server, one probe at a
    time (a caller arriving meanwhile gets that probe's answer). While the
    library waits for its first archive and one has just been dropped
    into the folder, converge first, so the server starts now instead of
    on the watchdog's next tick (and never reads "not set up" between)."""
    global _PROBE_TASK
    task = _PROBE_TASK
    if task is None or task.done() or task.get_loop() is not asyncio.get_running_loop():
        task = asyncio.ensure_future(_check_now(sdk))
        _PROBE_TASK = task
    # A caller that goes away doesn't cancel the probe the others wait on.
    return await asyncio.shield(task)


async def _check_now(sdk: PluginSDK) -> dict[str, Any] | None:
    row = await read_row(sdk)
    if (row is not None and row["status"] == "no_archives"
            and sdk.config.manage_server
            and provision.zim_set(sdk.config.zim_dir)):
        return await refresh(sdk)
    return await probe_and_update(sdk)


def refresh_soon(sdk: PluginSDK, *, reason: str) -> None:
    if _UNINSTALLING:
        return

    async def _run() -> None:
        try:
            await refresh(sdk)
        except Exception:  # noqa: BLE001
            log.exception("kiwix: background refresh (%s) failed", reason)

    # Kept until done: the uninstall hook cancels the ones still running
    # (and an untracked task can be collected mid-flight).
    task = asyncio.create_task(_run())
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


async def reap_lookups(sdk: PluginSDK) -> int:
    """Delete History rows older than "Lookup history (days)" (0 keeps
    them). Returns how many went."""
    from domovoi_plugin_kiwix import history

    days = history.retention_days(sdk)
    if days <= 0:
        return 0
    async with sdk.db.session_scope() as s:
        result = await s.execute(
            text(
                f"DELETE FROM {SCHEMA}.kiwix_lookups "
                "WHERE created_at < NOW() - make_interval(days => :d)"
            ),
            {"d": days},
        )
        gone = int(result.rowcount or 0)
        if gone > 0:
            await sdk.realtime.notify(s, "lookups_changed", "reaped")
    return gone
