"""Web-process entry point: ``register_web(ctx)``.

Standard split (tripwired at install, enforced by the import guard):
DB reads happen here against the plugin schema; anything needing the
live core (docker actions, lookups, the remote catalog, download
queueing) is PROXIED to the plugin's own core endpoints via ``ctx.core``
— this module imports nothing from the plugin's core-side code.

History: ``/history`` (GET) is a device-tier read of the household's
lookups with filters and paging (a lookup asked in a chat, from before
1.4.3 when those were still kept, is listed for an admin only; see
``public.HOUSEHOLD_LOOKUPS_SQL``); the person who asked rides it for an ADMIN only
(``admin_required`` passes: an admin Bearer, the admin dashboard cookie,
or before setup), never for the household token alone, and never in the
overview or the realtime snapshot. The wrong-answer flag and the dry run
are device-tier proxies; clearing History is admin.

Tiers: ``/overview`` carries the household's recent lookups (room,
question, extract, summary), so it is a device-tier read — the household
token (``X-Device-Token``, which every paired dashboard sends, or
``?device_token=``), an admin Bearer or the admin dashboard cookie; no
credential is 401. ``/lookup`` and ``/probe`` are device-tier actions on
both hops: the caller's credential is forwarded to the core route, which
checks it again. ``/badge`` (a count), ``/remote-catalog``, ``/starter``, ``/catalog-facets``
and ``/illustration/{uuid}`` (the public library's listing and its book
icons, fetched by the core) stay open reads; the server and download actions are
admin. The archive folder's path (``archive_folder``) rides the
household-tier overview only, never an open read or a realtime snapshot.

``SNAPSHOTS``: three channels. Downloads deliberately snapshot only
whole-percent progress (the writer throttles to 1% steps) so the poll
loop's diff stays calm; lookups exclude nothing churn-shaped (rows are
append-then-finalize).
"""

from __future__ import annotations

import base64
import json
import logging
import re
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from domovoi.webkit import admin_required, device_endpoint

from domovoi_plugin_kiwix.public import HOUSEHOLD_LOOKUPS_SQL, household_server, public_url

log = logging.getLogger(__name__)

_UUID_RE = re.compile(r"[0-9a-fA-F-]{32,36}")
_ICON_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})

_SERVER_COLUMNS = """
    managed, desired_state, status, container_state,
    container_name, image_tag, http_port, external_url,
    book_count, last_error
"""


class LookupBody(BaseModel):
    query: str = Field(..., min_length=1, max_length=500)


class WrongBody(BaseModel):
    wrong: bool = True
    note: str = Field(default="", max_length=500)


class DownloadBody(BaseModel):
    url: str = Field(..., min_length=8)
    book_name: str = Field(..., min_length=1)
    title: str = ""
    size_bytes: int = Field(default=0, ge=0)


def register_web(ctx: Any) -> None:
    ctx.add_router(build_router(ctx))


def build_router(ctx: Any) -> APIRouter:
    router = APIRouter()
    session_scope = ctx.db_session_scope

    @router.get("/overview")
    @device_endpoint        # carries the household's lookups: a paired device only
    async def overview(request: Request) -> dict[str, Any]:
        admin = await _is_admin(request)
        async with session_scope() as s:
            server = await _read_server(s, admin=admin)
            folder = await _read_archive_folder(s)
            zims = await _read_zims(s)
            dl = await _read_downloads(s)
            lookups = await _read_lookups(s)
        core_online, docker_available, search_lang, at_once = True, None, None, None
        try:
            state = await ctx.core.get("/v1/plugins/kiwix/state")
            docker_available = bool(state.get("docker_available"))
            search_lang = state.get("search_lang")
            at_once = state.get("downloads_at_once")
        except Exception as e:  # noqa: BLE001 — core down is a rendered state
            log.debug("kiwix overview: core state fetch failed: %s", e)
            core_online = False
        return {
            "server": server, "zims": zims, "downloads": dl,
            "lookups": lookups, "core_online": core_online,
            "docker_available": docker_available,
            "archive_folder": folder,
            "search_lang": search_lang,
            "downloads_at_once": at_once,
        }

    @router.get("/history")
    @device_endpoint        # the household's questions: a paired device only
    async def history_list(
        request: Request,
        room: str | None = None, status: str | None = None,
        book: str | None = None, origin: str | None = None,
        since: str | None = None, until: str | None = None,
        wrong: bool = False, limit: int = 25, cursor: str | None = None,
    ) -> dict[str, Any]:
        """One page of History, newest first (the dashboard's paging
        contract: limit + cursor in; items, total, has_more, next_cursor
        out), filtered by room, status, book (the answer's or any
        candidate's), origin, a date range and "flagged wrong". Who asked
        (``person_id``) is in the rows for an admin only; the household
        sees the room and the origin."""
        admin = await _is_admin(request)
        limit = max(1, min(int(limit), 100))
        where, params = _history_filters(
            room=room, status=status, book=book, origin=origin,
            since=since, until=until, wrong=wrong, admin=admin,
        )
        # Keyset paging on (created_at, id): a lookup recorded while the
        # list is open never shifts the next page.
        page_where, page_params = where, dict(params)
        if cursor:
            at, _, last_id = cursor.rpartition("|")
            try:
                page_params["c_at"] = datetime.fromisoformat(at)
                page_params["c_id"] = int(last_id)
            except ValueError:
                raise HTTPException(status_code=400, detail="unusable cursor") from None
            page_where = (f"{where} AND" if where else " WHERE") + " (created_at, id) < (:c_at, :c_id)"
        async with session_scope() as s:
            total = int((await s.execute(
                text(f"SELECT COUNT(*) FROM kiwix_lookups{where}"), params,
            )).scalar() or 0)
            rows = (await s.execute(
                text(
                    f"SELECT {_HISTORY_COLUMNS} FROM kiwix_lookups{page_where} "
                    "ORDER BY created_at DESC, id DESC LIMIT :limit"
                ),
                {**page_params, "limit": limit + 1},
            )).mappings().all()
            facets = await _history_facets(s, admin=admin)
        more = len(rows) > limit
        rows = rows[:limit]
        last = rows[-1] if rows else None
        return {
            "items": [_history_row(r, admin=admin) for r in rows],
            "total": total, "has_more": more,
            "next_cursor": f"{last['created_at'].isoformat()}|{last['id']}" if more and last else None,
            "facets": facets, "admin": admin,
        }

    @router.post("/history/{lookup_id}/wrong")
    @device_endpoint
    async def history_wrong(lookup_id: int, body: WrongBody,
                            request: Request) -> dict[str, Any]:
        return await ctx.core.post_admin(
            f"history/{lookup_id}/wrong", json=body.model_dump(), request=request
        )

    @router.post("/history/{lookup_id}/dry-run")
    @device_endpoint
    async def history_dry_run(lookup_id: int, request: Request) -> dict[str, Any]:
        return await ctx.core.post_admin(
            f"history/{lookup_id}/dry-run", request=request
        )

    @router.post("/history/clear")
    async def history_clear(request: Request) -> dict[str, Any]:
        return await ctx.core.post_admin("history/clear", request=request)

    @router.get("/badge")
    async def badge() -> dict[str, int]:
        async with session_scope() as s:
            row = (
                await s.execute(
                    text(
                        "SELECT COUNT(*) FROM kiwix_downloads "
                        "WHERE status IN ('pending', 'active')"
                    )
                )
            ).first()
        return {"active_downloads": int(row[0])}

    # ── Proxies to the plugin's CORE endpoints ─────────────────────────
    #
    # lookup/probe are household actions on BOTH hops (device tier: the
    # household token or an admin Bearer), so a paired phone or browser
    # can use them without the admin password; the caller's credential is
    # forwarded to the core route, which checks it again. The server and
    # download actions are admin-gated there — the same forwarding.

    @router.post("/lookup")
    @device_endpoint
    async def lookup(body: LookupBody, request: Request) -> dict[str, Any]:
        return await ctx.core.post_admin(
            "lookup", json=body.model_dump(), request=request
        )

    @router.get("/remote-catalog")
    async def remote_catalog(
        q: str | None = None, lang: str | None = None,
        category: str | None = None, tag: str | None = None,
        size: str | None = None, sort: str | None = None, limit: int = 30,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """One page of the library (the dashboard's paging contract:
        limit + cursor in; items, total, has_more, next_cursor out)."""
        # params= so a search term is encoded once, by the client, and
        # can never grow the query string it is carried in.
        params: dict[str, Any] = {"limit": limit}
        for key, value in (("q", q), ("lang", lang), ("category", category),
                           ("tag", tag), ("size", size), ("sort", sort),
                           ("cursor", cursor)):
            if value:
                params[key] = value
        try:
            return await ctx.core.get(
                "/v1/plugins/kiwix/remote-catalog", params=params
            )
        except HTTPException:
            raise                       # the core's own refusal (a bad filter)
        except Exception as e:  # noqa: BLE001 — core down is a rendered state
            log.debug("kiwix catalog: core fetch failed: %s", e)
            return {"items": [], "total": 0, "has_more": False,
                    "next_cursor": None, "unavailable": "core_offline"}

    @router.get("/catalog-status")
    async def catalog_status() -> dict[str, Any]:
        """When the core's copy of the catalog was fetched."""
        try:
            return await ctx.core.get("/v1/plugins/kiwix/remote-catalog/status")
        except Exception as e:  # noqa: BLE001
            log.debug("kiwix catalog status: core fetch failed: %s", e)
            return {"fetched_at": None, "books": None, "refreshing": False,
                    "internet_off": False, "core_offline": True}

    @router.post("/catalog-refresh")
    @device_endpoint
    async def catalog_refresh(request: Request) -> dict[str, Any]:
        """The refresh catalog button: the core fetches again (household
        tier on both hops; the core rate-limits it)."""
        return await ctx.core.post_admin("remote-catalog/refresh", request=request)

    @router.get("/catalog-facets")
    async def catalog_facets() -> dict[str, Any]:
        """The library's languages and categories, for the filters."""
        try:
            return await ctx.core.get("/v1/plugins/kiwix/remote-catalog/facets")
        except Exception as e:  # noqa: BLE001
            log.debug("kiwix facets: core fetch failed: %s", e)
            return {"languages": [], "categories": [], "unavailable": "core_offline"}

    @router.get("/illustration/{uuid}")
    async def illustration(uuid: str) -> Response:
        """A catalog book's icon, fetched by the core, so the browser
        never reaches the internet for it. Raster images only (checked on
        the core); cached by the browser for a week."""
        if not _UUID_RE.fullmatch(uuid):
            raise HTTPException(status_code=400, detail="unusable book id")
        try:
            got = await ctx.core.get(f"/v1/plugins/kiwix/remote-catalog/illustration/{uuid}")
            kind = str(got.get("type") or "")
            data = base64.b64decode(str(got.get("data") or ""), validate=True)
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001 — no icon is a rendered state
            log.debug("kiwix icon %s: %s", uuid, e)
            raise HTTPException(status_code=404, detail="no icon") from e
        if kind not in _ICON_TYPES or not data:
            raise HTTPException(status_code=404, detail="no icon")
        return Response(
            content=data, media_type=kind,
            headers={"Cache-Control": "public, max-age=604800",
                     "X-Content-Type-Options": "nosniff"},
        )

    @router.get("/starter")
    async def starter() -> dict[str, Any]:
        """The empty shelf's starter books (the core picks them)."""
        try:
            return await ctx.core.get("/v1/plugins/kiwix/starter")
        except Exception as e:  # noqa: BLE001 — core down is a rendered state
            log.debug("kiwix starter: core fetch failed: %s", e)
            return {"entries": [], "unavailable": "core_offline"}

    @router.post("/downloads")
    async def queue_download(body: DownloadBody, request: Request) -> dict[str, Any]:
        return await ctx.core.post_admin(
            "downloads", json=body.model_dump(), request=request
        )

    @router.post("/downloads/{download_id}/retry")
    async def retry_download(download_id: int, request: Request) -> dict[str, Any]:
        return await ctx.core.post_admin(
            f"downloads/{download_id}/retry", request=request
        )

    @router.post("/downloads/{download_id}/cancel")
    async def cancel_download(download_id: int, request: Request) -> dict[str, Any]:
        return await ctx.core.post_admin(
            f"downloads/{download_id}/cancel", request=request
        )

    @router.post("/server/start")
    async def start_server(request: Request) -> dict[str, Any]:
        return await ctx.core.post_admin("server/start", request=request)

    @router.post("/server/stop")
    async def stop_server(request: Request) -> dict[str, Any]:
        return await ctx.core.post_admin("server/stop", request=request)

    @router.post("/server/recreate")
    async def recreate_server(request: Request) -> dict[str, Any]:
        return await ctx.core.post_admin("server/recreate", request=request)

    @router.post("/probe")
    @device_endpoint
    async def probe_now(request: Request) -> dict[str, Any]:
        return await ctx.core.post_admin("probe", request=request)

    return router


# ─── Reads ────────────────────────────────────────────────────────────────

async def _read_server(session: AsyncSession, *, admin: bool = False) -> dict[str, Any] | None:
    row = (
        await session.execute(
            text(f"SELECT {_SERVER_COLUMNS} FROM kiwix_server WHERE id = 1")
        )
    ).mappings().first()
    if not row:
        return None
    out = dict(row)
    out["external_url"] = public_url(out.get("external_url"))
    # A household device never reads this house's suffix or the core's and
    # Docker's own error text (an admin does).
    return out if admin else household_server(out)


async def _read_archive_folder(session: AsyncSession) -> str | None:
    row = (
        await session.execute(
            text("SELECT archive_folder FROM kiwix_server WHERE id = 1")
        )
    ).first()
    return row[0] if row else None


async def _read_zims(session: AsyncSession) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            text(
                "SELECT name, title, description, language, category, "
                "has_fts, size_bytes, article_count, illustration_path "
                "FROM kiwix_zims ORDER BY size_bytes DESC"
            )
        )
    ).mappings().all()
    return [dict(r) for r in rows]


async def _read_downloads(session: AsyncSession) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            text(
                # The queue as it will run: what is downloading, then
                # what starts next (smallest first, as the worker picks),
                # then what finished or failed, newest first.
                "SELECT id, book_name, title, total_bytes, downloaded_bytes, "
                "status, error FROM kiwix_downloads "
                "WHERE status IN ('pending', 'active') "
                "   OR updated_at > NOW() - interval '1 day' "
                "ORDER BY CASE status WHEN 'active' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END, "
                "CASE WHEN status = 'pending' THEN (total_bytes <= 0) END, "
                "CASE WHEN status = 'pending' THEN total_bytes END, "
                "CASE WHEN status IN ('active', 'pending') THEN id END, "
                "id DESC LIMIT 20"
            )
        )
    ).mappings().all()
    return [dict(r) for r in rows]


async def _read_lookups(session: AsyncSession) -> list[dict[str, Any]]:
    rows = (
        await session.execute(
            text(
                "SELECT id, room_id, origin, question, article_title, "
                "book_name, article_path, extract, summary, status "
                # Every paired device and the live snapshot read this: never
                # a lookup asked in a chat (R7-KIWIX-1).
                f"FROM kiwix_lookups WHERE {HOUSEHOLD_LOOKUPS_SQL} "
                "ORDER BY id DESC LIMIT 25"
            )
        )
    ).mappings().all()
    return [dict(r) for r in rows]


# ─── History ──────────────────────────────────────────────────────────────

_HISTORY_COLUMNS = (
    "id, room_id, origin, person_id, question, search_pattern, books, "
    "candidates, decision, decision_reason, status, article_title, "
    "book_name, article_path, extract, summary, summary_model, answer, "
    "search_ms, fetch_ms, summary_ms, wrong, wrong_note, wrong_at, "
    "created_at, updated_at"
)
_HISTORY_STATUSES = frozenset({
    "done", "no_results", "refused", "error", "unreadable", "summarizing",
    "extract_only", "failed",
})


async def _is_admin(request: Request) -> bool:
    """Whether the caller passes the admin tier, as the core decides it
    (``webkit.admin_required``: an admin Bearer, or the admin dashboard
    cookie on a read; also before setup, when there is no admin yet).
    The household token alone is not admin."""
    try:
        await admin_required(request)
    except HTTPException:
        return False
    return True


def _when(value: str | None, name: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=400, detail=f"unusable {name} date") from None


def _history_filters(*, room, status, book, origin, since, until, wrong,
                     admin: bool = False) -> tuple[str, dict[str, Any]]:
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if not admin:
        # A lookup asked in a chat is the chat's: admins only (R7-KIWIX-1).
        clauses.append(HOUSEHOLD_LOOKUPS_SQL)
    if room:
        if room == "-":                # no room: the dashboard, chat lookups
            clauses.append("room_id IS NULL")
        else:
            clauses.append("room_id = :room")
            params["room"] = room
    if status:
        if status not in _HISTORY_STATUSES:
            raise HTTPException(status_code=400, detail="unknown status")
        clauses.append("status = :status")
        params["status"] = status
    if book:
        clauses.append(
            "(book_name = :book OR candidates @> CAST(:book_json AS JSONB))"
        )
        params["book"] = book
        params["book_json"] = json.dumps([{"book": book}])
    if origin:
        clauses.append("origin = :origin")
        params["origin"] = origin
    start, end = _when(since, "since"), _when(until, "until")
    if start:
        clauses.append("created_at >= :since")
        params["since"] = start
    if end:
        clauses.append("created_at < :until")
        params["until"] = end
    if wrong:
        clauses.append("wrong")
    return (" WHERE " + " AND ".join(clauses) if clauses else ""), params


async def _history_facets(session: AsyncSession, *, admin: bool = False) -> dict[str, Any]:
    """What the filters offer: the rooms, books and origins in the
    History rows the caller may read."""
    seen = "" if admin else f" AND {HOUSEHOLD_LOOKUPS_SQL}"
    rooms = (await session.execute(text(
        f"SELECT DISTINCT room_id FROM kiwix_lookups WHERE room_id IS NOT NULL{seen} "
        "ORDER BY room_id LIMIT 200"))).scalars().all()
    books = (await session.execute(text(
        f"SELECT DISTINCT book_name FROM kiwix_lookups WHERE book_name IS NOT NULL{seen} "
        "ORDER BY book_name LIMIT 200"))).scalars().all()
    origins = (await session.execute(text(
        f"SELECT DISTINCT origin FROM kiwix_lookups WHERE TRUE{seen} ORDER BY origin"))).scalars().all()
    return {"rooms": list(rooms), "books": list(books), "origins": list(origins)}


def _history_row(row: Any, *, admin: bool) -> dict[str, Any]:
    out = {
        k: (v.isoformat() if isinstance(v, datetime) else v)
        for k, v in dict(row).items()
    }
    for key in ("books", "candidates"):
        if isinstance(out.get(key), str):      # a driver that hands JSON back as text
            try:
                out[key] = json.loads(out[key])
            except ValueError:
                out[key] = None
    if not admin:
        out.pop("person_id", None)
    return out


# ─── Realtime snapshots ───────────────────────────────────────────────────

async def snapshot_server(session: AsyncSession) -> dict[str, Any]:
    return {"server": await _read_server(session)}


async def snapshot_downloads(session: AsyncSession) -> dict[str, Any]:
    return {"downloads": await _read_downloads(session)}


async def snapshot_lookups(session: AsyncSession) -> dict[str, Any]:
    return {"lookups": await _read_lookups(session)}


SNAPSHOTS = {
    "snapshot_server": snapshot_server,
    "snapshot_downloads": snapshot_downloads,
    "snapshot_lookups": snapshot_lookups,
}
