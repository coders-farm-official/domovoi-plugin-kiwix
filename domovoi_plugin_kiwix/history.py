"""Lookup History, the core side: the "this answer was wrong" flag, clear
all, the question a dry run re-asks, and the retention sweep.

Rows are written by ``answers`` (every lookup, failures included) and
read by the dashboard process (``web.py``), which shows the person who
asked to admins only.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import text

from domovoi.sdk import PluginSDK, Worker

from domovoi_plugin_kiwix import SCHEMA, server
from domovoi_plugin_kiwix.public import HOUSEHOLD_LOOKUPS_SQL

log = logging.getLogger(__name__)

#: Longest "wrong answer" note kept.
NOTE_MAX = 500


async def flag_wrong(sdk: PluginSDK, lookup_id: int, *, wrong: bool,
                     note: str | None) -> dict[str, Any] | None:
    """Mark a lookup's answer wrong (with a short note) or clear the
    mark. None when there is no such row, or it is a lookup asked in a
    chat (kept before 1.4.3; R7-KIWIX-1), which the household can't read."""
    note = (note or "").strip()[:NOTE_MAX] or None
    async with sdk.db.session_scope() as s:
        row = (
            await s.execute(
                text(
                    f"UPDATE {SCHEMA}.kiwix_lookups SET wrong = :wrong, "
                    "wrong_note = CASE WHEN :wrong THEN CAST(:note AS TEXT) END, "
                    "wrong_at = CASE WHEN :wrong THEN NOW() END "
                    f"WHERE id = :id AND {HOUSEHOLD_LOOKUPS_SQL} "
                    "RETURNING id, wrong, wrong_note, wrong_at"
                ),
                {"wrong": bool(wrong), "note": note, "id": int(lookup_id)},
            )
        ).mappings().first()
        if row is None:
            return None
        await sdk.realtime.notify(s, "lookups_changed", "flagged")
    out = dict(row)
    out["wrong_at"] = out["wrong_at"].isoformat() if out["wrong_at"] else None
    return out


async def clear_all(sdk: PluginSDK) -> int:
    """Delete every History row (admin). Returns how many went."""
    async with sdk.db.session_scope() as s:
        result = await s.execute(text(f"DELETE FROM {SCHEMA}.kiwix_lookups"))
        gone = int(result.rowcount or 0)
        await sdk.realtime.notify(s, "lookups_changed", "cleared")
    log.info("kiwix: History cleared (%d rows)", gone)
    return gone


# The house's "forget" reaching the History (security review 2026-11-23
# M8). A core that announces deleted voice history (the event below)
# gets the matching lookups deleted too; an older core has no such event,
# and the install warning says so.
VOICE_HISTORY_DELETED = "core.voice_history_deleted"


async def forget(sdk: PluginSDK, person_id: int | None) -> int:
    """Delete what the house was told to forget: one person's lookups, or
    (``person_id`` None: all voice history deleted) every lookup asked
    by voice. Returns how many went."""
    if person_id is None:
        sql, params = (f"DELETE FROM {SCHEMA}.kiwix_lookups WHERE origin = 'voice'", {})
    else:
        sql, params = (
            f"DELETE FROM {SCHEMA}.kiwix_lookups WHERE person_id = :pid",
            {"pid": int(person_id)},
        )
    async with sdk.db.session_scope() as s:
        gone = int((await s.execute(text(sql), params)).rowcount or 0)
        if gone:
            await sdk.realtime.notify(s, "lookups_changed", "forgotten")
    log.info("kiwix: forgot %d History row(s) (%s)", gone,
             "all voice" if person_id is None else "one person")
    return gone


def follow_forget(sdk: PluginSDK) -> bool:
    """Subscribe to the core's voice-history deletions. False on a core
    that doesn't announce them (the event is unknown there)."""

    async def _on(evt) -> None:
        payload = getattr(evt, "payload", None) or {}
        pid = payload.get("person_id")
        try:
            await forget(sdk, int(pid) if pid is not None else None)
        except Exception:  # noqa: BLE001 — never the core's problem
            log.exception("kiwix: forgetting History rows failed")

    try:
        sdk.events.subscribe(VOICE_HISTORY_DELETED, _on)
    except (ValueError, KeyError, AttributeError):
        return False
    return True


_HOST_KEEP_DAYS = {"30": 30, "90": 90, "365": 365}


def retention_days(sdk: PluginSDK) -> int:
    """Days History rows are kept (0: kept). The plugin's own setting,
    but never longer than the house keeps what people say when the core
    lets a plugin read that ("voice_history_keep")."""
    own = int(sdk.config.lookup_retention_days)
    try:
        host = getattr(sdk.core_config, "voice_history_keep", None)
    except Exception:  # noqa: BLE001 — not on the plugin-readable list
        host = None
    host_days = _HOST_KEEP_DAYS.get(str(host)) if host is not None else None
    if host_days is None:
        return max(own, 0)
    return host_days if own <= 0 else min(own, host_days)


async def pattern_of(sdk: PluginSDK, lookup_id: int) -> str | None:
    """The words a past lookup sent to Kiwix (its question for a row
    from before 1.3.0), for the dry run. None for a lookup asked in a
    chat (kept before 1.4.3): the household's dry run can't read its
    words back (R7-KIWIX-1)."""
    async with sdk.db.session_scope() as s:
        row = (
            await s.execute(
                text(
                    f"SELECT COALESCE(search_pattern, question) "
                    f"FROM {SCHEMA}.kiwix_lookups WHERE id = :id AND {HOUSEHOLD_LOOKUPS_SQL}"
                ),
                {"id": int(lookup_id)},
            )
        ).first()
    return row[0] if row else None


class KiwixHistoryCleanup(Worker):
    """Deletes History rows older than "Lookup history (days)" (30 by
    default; 0 keeps them). Runs whether or not Domovoi manages the
    server, so retention never depends on the watchdog."""

    name = "kiwix_history_cleanup"
    enabled_setting = None
    interval_setting = "history_cleanup_interval_sec"
    stub_suppressed = True
    requires_online = False

    def __init__(self, sdk: PluginSDK) -> None:
        self.sdk = sdk

    async def tick(self) -> None:
        gone = await server.reap_lookups(self.sdk)
        if gone:
            log.info("kiwix: History retention removed %d rows", gone)
