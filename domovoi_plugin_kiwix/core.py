"""Core-process entry point: ``register(ctx)``.

Wires config → the KiwixHandler (band 460, chat-exposed) → the watchdog
+ downloader workers → the ``kiwix_provision`` startup hook → the core
HTTP router. Deliberate non-goal (blueprint philosophy): disable does
NOT stop the Kiwix container — someone may be mid-article. Uninstalling
does (SDK 1.22, ``ctx.on_uninstall``, uninstall.py): the server container
goes on keep and purge, the books in the archive folder never do. For a
DISABLED plugin the core runs register() in cleanup-only mode
(``ctx.cleanup_only``): then only the settings and the uninstall hook are
registered, nothing else (no event subscription, no lookup source).

Router notes: the remote-catalog read is open; the dashboard lookup
and the status probe are household actions on the DEVICE tier (the
household token any paired browser or phone sends, or an admin Bearer —
a lookup is recorded in the Library feed and a probe runs the docker CLI,
so neither is open to the LAN); server mutations and download queueing
are admin-gated (downloads commit gigabytes of disk). NOTE: /state, not
/status — core owns GET /v1/plugins/{slug}/status. History: the wrong-answer
flag and the dry run are household actions (device tier); clearing all
History is admin.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from domovoi.sdk import PluginSDK, device_endpoint

from domovoi_plugin_kiwix import (
    answers, catalog, downloads, extract, history, names, provision, server, uninstall,
)
from domovoi_plugin_kiwix.handlers.kiwix import KiwixHandler
from domovoi_plugin_kiwix.public import public_server
from domovoi_plugin_kiwix.settings import KIWIX_FIELDSPECS, KiwixSettings
from domovoi_plugin_kiwix.workers import KiwixDownloader, KiwixWatchdog

log = logging.getLogger(__name__)


def register(ctx: Any) -> None:
    sdk: PluginSDK = ctx.sdk

    ctx.add_config(KiwixSettings, KIWIX_FIELDSPECS)
    # This house's Docker names (SDK 1.27; bare names on an older core).
    names.bind(ctx)

    # Uninstall (SDK 1.22): remove the server container. Additive: a core before 1.22 has
    # no on_uninstall and never loads a disabled plugin for its cleanup, so
    # there uninstalling leaves the server running, as before. Nothing of
    # 1.22 is referenced at import time.
    async def _on_uninstall(data: str) -> None:
        await uninstall.run(sdk, data)

    on_uninstall = getattr(ctx, "on_uninstall", None)
    if on_uninstall is not None:
        on_uninstall(_on_uninstall)
    cleanup_only = bool(getattr(ctx, "cleanup_only", False))
    if cleanup_only:
        # A disabled plugin being uninstalled: the hook is all the core
        # runs. No handler, worker, startup pass, guard, event or route.
        return
    # A live load: converging is allowed (again).
    server.end_uninstall()

    ctx.add_handler(KiwixHandler(sdk))
    ctx.add_worker(KiwixWatchdog(sdk))
    ctx.add_worker(KiwixDownloader(sdk))
    ctx.add_worker(history.KiwixHistoryCleanup(sdk))

    async def _provision() -> None:
        """First convergence pass. Under stubs (test cores) only the
        row is ensured — no docker, no folders, no network."""
        await server.ensure_row(sdk)
        if sdk.core_config.use_stubs:
            return
        await server.refresh(sdk)

    ctx.add_startup_hook(
        _provision, name="kiwix_provision", after="core.db_ready",
    )

    # The core's container guard (SDK 1.5): what the Kiwix container should
    # look like right now (guard.py). An older core has no add_container,
    # ignores the manifest's [[containers]], and doesn't watch it.
    if hasattr(ctx, "add_container"):
        from domovoi_plugin_kiwix import guard

        ctx.add_container(guard.CONTAINER_ID, lambda: guard.expectation(sdk))

    # The offline library as a lookup source (SDK 1.8): Chat, the phone
    # app at home and "double check" search it first, with no permission
    # card (lookup_source.py). An older core has no add_lookup_source.
    from domovoi_plugin_kiwix import lookup_source

    lookup_source.register(ctx, sdk)

    # The house's "forget" reaches the History on a core that announces it.
    history.follow_forget(sdk)

    ctx.add_router(_build_core_router(sdk))
    log.info("kiwix plugin registered (band 460, 3 workers + provision hook)")


# ─── The plugin's core router (/v1/plugins/kiwix/...) ────────────────────


class LookupBody(BaseModel):
    query: str = Field(..., min_length=1, max_length=500)


class WrongBody(BaseModel):
    wrong: bool = True
    note: str = Field(default="", max_length=history.NOTE_MAX)


class DownloadBody(BaseModel):
    url: str = Field(..., min_length=8)
    book_name: str = Field(..., min_length=1)
    title: str = ""
    size_bytes: int = Field(default=0, ge=0)


# Household-token lookups and dry runs (security review 2026-11-23 L60):
# each one is several requests to the Kiwix server, so a paired device
# gets a small allowance, shared by the house.
LOOKUPS_PER_MINUTE = 30


class _Allowance:
    def __init__(self, per_minute: int) -> None:
        self.per_minute = per_minute
        self._times: list[float] = []

    def take(self) -> None:
        now = time.monotonic()
        self._times = [t for t in self._times if now - t < 60.0]
        if len(self._times) >= self.per_minute:
            raise HTTPException(
                status_code=429,
                detail="too many lookups at once; try again in a minute",
            )
        self._times.append(now)


def _build_core_router(sdk: PluginSDK) -> APIRouter:
    router = APIRouter()
    allowance = _Allowance(LOOKUPS_PER_MINUTE)

    @router.get("/state")
    async def kiwix_state():
        # Open read: never the server row (its archive folder, and any
        # credentials in the external URL). The overview has the card.
        return {
            "docker_available": provision.docker_available(),
            "managed": bool(sdk.config.manage_server),
            # The household's first search language: the catalog view's
            # default language filter.
            "search_lang": _first_lang(sdk),
            "downloads_at_once": downloads.slots(sdk),
        }

    @router.post("/probe")
    @device_endpoint        # bounded status refresh: the household token
    async def probe_now():
        row = await server.check_now(sdk)
        return {"server": public_server(row)}

    @router.post("/server/start")
    async def start_server():
        _require_managed(sdk)
        await server.set_desired_state(sdk, "running")
        server.refresh_soon(sdk, reason="api_start")
        return {"ok": True, "desired_state": "running"}

    @router.post("/server/stop")
    async def stop_server():
        _require_managed(sdk)
        await server.set_desired_state(sdk, "stopped")
        server.refresh_soon(sdk, reason="api_stop")
        return {"ok": True, "desired_state": "stopped"}

    @router.post("/server/recreate")
    async def recreate_server():
        _require_managed(sdk)
        if not provision.docker_available():
            raise HTTPException(status_code=409, detail="docker CLI not found on PATH")
        try:
            name = names.container_name(str(sdk.config.container_name))
        except names.NotSettled as e:
            raise HTTPException(status_code=409, detail=f"the Kiwix server isn't ready yet: {e}") from None
        try:
            await names.guard(name, fresh=True)
        except names.ClaimedElsewhere as e:
            raise HTTPException(status_code=409, detail=str(e)) from None
        except names.NotSettled as e:
            raise HTTPException(status_code=409, detail=f"the Kiwix server isn't ready yet: {e}") from None
        await provision.remove_container(name)
        await server._update_row(sdk, {"zims_signature": None}, notify_reason=None)
        await server.set_desired_state(sdk, "running")
        server.refresh_soon(sdk, reason="api_recreate")
        return {"ok": True, "recreating": True}

    @router.post("/lookup")
    @device_endpoint        # the dashboard search box; recorded in the Library feed
    async def dashboard_lookup(body: LookupBody):
        allowance.take()
        result = await answers.perform(
            sdk, body.query, room_id=None, origin="web"
        )
        if isinstance(result, str):
            return {"ok": False, "message": result}
        return {
            "ok": True,
            "article_title": result.article_title,
            "book_name": result.book_name,
            "article_path": result.article_path,
            "extract": result.lead_text,
            "context": extract.context_of(
                result.parsed(), body.query,
                max_chars=int(sdk.config.context_max_chars),
            ),
        }

    # ── History (the Library's History tab; reads are in web.py) ───────

    @router.post("/history/{lookup_id}/wrong")
    @device_endpoint        # a household note on a household lookup
    async def history_wrong(lookup_id: int, body: WrongBody):
        row = await history.flag_wrong(sdk, lookup_id, wrong=body.wrong, note=body.note)
        if row is None:
            raise HTTPException(status_code=404, detail="no lookup with that id")
        return {"ok": True, **row}

    @router.post("/history/{lookup_id}/dry-run")
    @device_endpoint        # the same search a household lookup runs; nothing recorded
    async def history_dry_run(lookup_id: int):
        allowance.take()
        pattern = await history.pattern_of(sdk, lookup_id)
        if pattern is None:
            raise HTTPException(status_code=404, detail="no lookup with that id")
        return {"ok": True, "lookup_id": lookup_id,
                **await answers.dry_run(sdk, pattern)}

    @router.post("/history/clear")
    async def history_clear():
        """Delete every History row (admin: the household can't get it back)."""
        return {"ok": True, "deleted": await history.clear_all(sdk)}

    @router.get("/remote-catalog")
    async def remote_catalog(
        q: str | None = None, lang: str | None = None,
        category: str | None = None, tag: str | None = None,
        size: str = "", sort: str = "", limit: int = 30,
        cursor: str | None = None,
    ):
        """Browse the configured library a page at a time (catalog.py).
        Open read — queueing a download is the gated step. An empty page
        says why in ``unavailable``: ``internet_off`` or ``unreachable``."""
        if catalog.internet_turned_off(sdk):
            return _no_page("internet_off")
        try:
            page = await catalog.browse(
                catalog.remote(sdk), q=q, lang=lang, category=category,
                tag=tag, size=size, sort=sort, limit=limit, cursor=cursor,
            )
        except catalog.BadFilter as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return page if page is not None else _no_page("unreachable")

    @router.get("/remote-catalog/status")
    async def remote_catalog_status():
        """When the kept copy of the catalog was fetched, for the page's
        "catalog updated 3h ago" (no fetch)."""
        return {**catalog.catalog_status(str(sdk.config.remote_catalog_url).rstrip("/")),
                "internet_off": catalog.internet_turned_off(sdk)}

    @router.post("/remote-catalog/refresh")
    @device_endpoint        # a household action: one bounded fetch, rate-limited
    async def remote_catalog_refresh():
        """The page's refresh catalog button (catalog.refresh_catalog)."""
        if catalog.internet_turned_off(sdk):
            return {**catalog.catalog_status(str(sdk.config.remote_catalog_url).rstrip("/")),
                    "refreshed": False, "busy": False, "internet_off": True,
                    "reason": "internet access is turned off for this box (Settings → Internet)"}
        return {**await catalog.refresh_catalog(catalog.remote(sdk)), "internet_off": False}

    @router.get("/remote-catalog/facets")
    async def remote_catalog_facets():
        """The library's languages and categories, for the filters."""
        if catalog.internet_turned_off(sdk):
            return {"languages": [], "categories": [], "unavailable": "internet_off"}
        got = await catalog.facets(catalog.remote(sdk))
        if got is None:
            return {"languages": [], "categories": [], "unavailable": "unreachable"}
        return got

    @router.get("/remote-catalog/illustration/{uuid}")
    async def remote_catalog_illustration(uuid: str):
        """A book's 48 px icon, base64 in JSON (the dashboard's core hop
        carries JSON); 404 when there is none to show."""
        if catalog.internet_turned_off(sdk):
            raise HTTPException(status_code=404, detail="no icon (internet off)")
        try:
            got = await catalog.illustration(catalog.remote(sdk), uuid)
        except catalog.BadFilter as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        if got is None:
            raise HTTPException(status_code=404, detail="no icon")
        return got

    @router.get("/starter")
    async def starter():
        """A few small, popular books to start an empty shelf with (the
        smallest flavour of each). Open read, like /remote-catalog. Never
        an error: ``unavailable`` says why the list is empty —
        ``internet_off`` (Settings → Internet) or ``unreachable``."""
        if catalog.internet_turned_off(sdk):
            return {"entries": [], "unavailable": "internet_off"}
        remote = catalog.remote(sdk)
        found = await asyncio.gather(
            *(remote.catalog_entries(name=n, count=10) for n in STARTER_BOOKS)
        )
        if all(f is None for f in found):
            return {"entries": [], "unavailable": "unreachable"}
        picked = []
        for name, entries in zip(STARTER_BOOKS, found):
            flavours = [
                e for e in entries or [] if e.name == name and e.download_url
            ]
            if flavours:
                smallest = min(flavours, key=lambda e: e.size_bytes or float("inf"))
                picked.append(catalog.entry_json(smallest))
        return {"entries": picked, "unavailable": None}

    @router.post("/downloads")
    async def queue_download(body: DownloadBody):
        result = await downloads.enqueue(
            sdk, url=body.url, book_name=body.book_name,
            title=body.title, size_bytes=body.size_bytes,
        )
        if not result.get("ok"):
            # 400 = the URL was refused (not from the configured
            # library); 409 = a duplicate or not enough disk.
            raise HTTPException(
                status_code=int(result.get("status") or 409),
                detail=result.get("error"),
            )
        return result

    @router.post("/downloads/{download_id}/retry")
    async def retry_download(download_id: int):
        """A failed download, queued again (admin, like queueing)."""
        result = await downloads.retry(sdk, download_id)
        if not result.get("ok"):
            raise HTTPException(
                status_code=int(result.get("status") or 409),
                detail=result.get("error"),
            )
        return result

    @router.post("/downloads/{download_id}/cancel")
    async def cancel_download(download_id: int):
        if not await downloads.cancel(sdk, download_id):
            raise HTTPException(
                status_code=404, detail="no cancellable download with that id"
            )
        return {"ok": True}

    return router


# The empty shelf's starter list: small, popular English books, by their
# catalog name. Each is offered in its smallest flavour (mini over nopic
# over maxi). Checked against library.kiwix.org 2026-10-17: about 280 MB,
# 170 MB, 320 MB and 4 MB.
STARTER_BOOKS = (
    "wikipedia_en_top",         # Best of Wikipedia
    "wikipedia_en_medicine",    # WikiMed Medical Encyclopedia
    "wikipedia_en_100",         # Wikipedia 100
    "devdocs_en_python",        # Python Docs (DevDocs)
)



def _no_page(why: str) -> dict[str, Any]:
    return {"items": [], "total": 0, "has_more": False, "next_cursor": None,
            "unavailable": why}


def _first_lang(sdk: PluginSDK) -> str | None:
    for code in str(sdk.config.search_langs).split(","):
        code = code.strip().lower()
        if code:
            return code
    return None


def _require_managed(sdk: PluginSDK) -> None:
    if not sdk.config.manage_server:
        raise HTTPException(
            status_code=409,
            detail="manage_server is off — this Kiwix is not managed by Domovoi",
        )
