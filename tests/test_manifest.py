"""Manifest contract — the parse the install pipeline runs."""

from __future__ import annotations

from pathlib import Path

from domovoi.plugins_runtime.manifest import parse_manifest_dir

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def test_manifest_parses_and_declares_the_contract():
    m = parse_manifest_dir(PLUGIN_ROOT)

    assert m.slug == "kiwix"
    assert m.publisher == "Coders Farm"
    assert m.license == "MIT"
    # Progressive summaries need sdk.speech (SDK 1.1) and the household
    # actions need @device_endpoint (SDK 1.3) → SDK 1.3 floor.
    assert m.domovoi_api.startswith(">=1.3")

    assert m.entry_core == "domovoi_plugin_kiwix.core"
    assert m.entry_web == "domovoi_plugin_kiwix.web"

    (handler,) = m.handlers
    assert handler.name == "kiwix"
    assert handler.band == 460
    assert handler.requires_network == "no"
    assert handler.chat_exposed is True
    assert "look up quantum entanglement" in handler.corpus

    kinds = {w.name: w.kind for w in m.workers}
    assert kinds == {
        "kiwix_watchdog": "poll",
        "kiwix_history_cleanup": "poll",
        "kiwix_downloader": "poll",
        "kiwix_provision": "startup",
    }

    channels = {r.notify_channel: (r.realtime_channel, r.snapshot)
                for r in m.realtime}
    assert channels == {
        "plugin_kiwix_server_changed": ("kiwix.server", "snapshot_server"),
        "plugin_kiwix_downloads_changed": ("kiwix.downloads", "snapshot_downloads"),
        "plugin_kiwix_lookups_changed": ("kiwix.lookups", "snapshot_lookups"),
    }

    (page,) = m.web_pages
    assert page.route == "library"
    assert page.nav_label == "Library"
    assert page.badge and page.badge.get("key") == "active_downloads"

    assert m.permissions.get("network") is True
    assert m.permissions.get("subprocess") is True
    assert m.permissions.get("filesystem_outside_data") is True
    assert len(m.warnings) >= 4

    assert m.python_requirements == ()
    tools = {t.tool: t.required for t in m.system_requirements}
    assert tools == {"docker": True}
