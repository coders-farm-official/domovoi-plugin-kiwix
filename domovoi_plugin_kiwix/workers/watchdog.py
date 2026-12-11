"""KiwixWatchdog — the convergence loop (blueprint) + housekeeping.

Every tick: reconcile docker toward settings + desired_state (the ZIM
file set is in the drift signature, so dropped/downloaded archives get
served within a tick), probe the catalog endpoint, sync the local shelf
cache when the book count moves. (Old lookup rows are reaped by the
History cleanup worker, ``history.KiwixHistoryCleanup``, since 1.3.0.)
"""

from __future__ import annotations

import logging

from domovoi.sdk import PluginSDK, Worker

from domovoi_plugin_kiwix import server

log = logging.getLogger(__name__)


class KiwixWatchdog(Worker):
    name = "kiwix_watchdog"
    enabled_setting = "watchdog_enabled"
    interval_setting = "watchdog_interval_sec"
    stub_suppressed = True
    requires_online = False          # docker + LAN probe are local

    def __init__(self, sdk: PluginSDK) -> None:
        self.sdk = sdk

    async def tick(self) -> None:
        await server.refresh(self.sdk)
