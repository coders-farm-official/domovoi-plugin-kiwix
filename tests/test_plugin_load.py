"""Full loader round-trip with every sibling plugin's corpus — four
plugins now share the voice space; the dry-run proves nobody poaches."""

from __future__ import annotations

from pathlib import Path

import pytest

from domovoi import bootstrap
from domovoi.handlers import HANDLER_BY_NAME
from domovoi.plugins_runtime.loader import LOADER
from domovoi.plugins_runtime.manifest import parse_manifest_dir
from domovoi.plugins_runtime.workers import WORKERS

from tests.conftest import requires_db

pytestmark = [pytest.mark.asyncio, requires_db]

PLUGIN_ROOT = Path(__file__).resolve().parents[1]

FOREIGN = [
    ("play 97.5 fm", "radio"),
    ("tune to the news station", "radio"),
    ("start the video server", "jellyfin"),
    ("is the video server running", "jellyfin"),
    ("start the game server", "romm"),
    ("play white noise", "sleep"),
    ("play ocean sounds in the bedroom", "sleep"),
]


async def test_load_register_contracts_unload() -> None:
    bootstrap.register_nvidia_dlls()
    manifest = parse_manifest_dir(PLUGIN_ROOT)

    lp = await LOADER.load_plugin(
        slug="kiwix",
        install_dir=PLUGIN_ROOT,
        manifest=manifest,
        foreign_corpus=FOREIGN,
        update_registry_status=False,
    )
    try:
        handler = HANDLER_BY_NAME.get("kiwix")
        assert handler is not None and handler.plugin_slug == "kiwix"
        assert handler.priority_band == 460
        assert handler.chat_exposed is True

        assert WORKERS.worker_names("kiwix") == {
            "kiwix_watchdog": "poll",
            "kiwix_history_cleanup": "poll",
            "kiwix_downloader": "poll",
        }
        assert WORKERS.hook_names("kiwix") == ["kiwix_provision"]

        assert lp.sdk.config is not None
        assert lp.sdk.config.http_port == 9467
        # The speech plane is present on the injected facade (SDK 1.1).
        assert hasattr(lp.sdk, "speech")
        # The core's container guard (SDK 1.5) is told about the server.
        assert set(lp.context.containers) == {"server"}
    finally:
        await LOADER.unload_plugin("kiwix")

    assert "kiwix" not in HANDLER_BY_NAME
    assert WORKERS.worker_names("kiwix") == {}
