"""KiwixDownloader — drains the archive download queue.

Up to "Downloads at once" (1-3, default 2; 1.2.3) jobs run side by side,
each streamed with Range resume into its own .part (a failed or crashed
download's .part survives and continues on re-queue). The tick stays
while any runs: whenever one finishes, or every interval, it touches its
claims' heartbeat and fills the free slots with the smallest pending
books (downloads.claim_next). The worker runner owns the loop; when it
stops the worker it cancels the tick, and every running job hands its
row back to the queue on the way out. requires_online: these are
multi-gigabyte fetches from library.kiwix.org's mirrors; skipping ticks
offline keeps the failure column honest.

A finished download refreshes the server straight away (the archive set
changed, so the container is created or recreated), instead of waiting
for the watchdog's next tick: the Library tab's first book shows up as
soon as it lands.
"""

from __future__ import annotations

import asyncio
import logging

from domovoi.sdk import PluginSDK, Worker

from domovoi_plugin_kiwix import downloads, server

log = logging.getLogger(__name__)


class KiwixDownloader(Worker):
    name = "kiwix_downloader"
    enabled_setting = "downloader_enabled"
    interval_setting = "downloader_interval_sec"
    stub_suppressed = True
    requires_online = True

    def __init__(self, sdk: PluginSDK) -> None:
        self.sdk = sdk

    async def _fill(self, running: dict[int, asyncio.Task]) -> None:
        while len(running) < downloads.slots(self.sdk):
            job = await downloads.claim_next(self.sdk)
            if job is None:
                return
            running[job["id"]] = asyncio.create_task(
                self._run(job), name=f"kiwix-download-{job['id']}"
            )

    async def _run(self, job: dict) -> None:
        try:
            await downloads.run_one(self.sdk, job)
        except asyncio.CancelledError:
            # The worker is stopping: the row goes back to the queue now
            # (not after the stale-claim wait) and resumes on next start.
            await asyncio.shield(downloads.release(self.sdk, job["id"]))
            raise
        if await downloads._status_of(self.sdk, job["id"]) == "done":
            await server.refresh(self.sdk)

    async def tick(self) -> None:
        running: dict[int, asyncio.Task] = {}
        interval = max(1.0, float(getattr(self.sdk.config, "downloader_interval_sec", 10.0)))
        try:
            await self._fill(running)
            while running:
                done, _ = await asyncio.wait(
                    running.values(), timeout=interval,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in done:
                    if not task.cancelled() and task.exception() is not None:
                        log.warning("kiwix: a download task failed: %s", task.exception())
                running = {i: t for i, t in running.items() if not t.done()}
                await downloads.heartbeat(self.sdk, list(running))
                await self._fill(running)
        finally:
            for task in running.values():
                task.cancel()
            if running:
                await asyncio.gather(*running.values(), return_exceptions=True)
