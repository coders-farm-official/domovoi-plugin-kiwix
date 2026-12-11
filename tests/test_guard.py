"""What the plugin tells the core's container guard (SDK 1.5): guard.py
and the [[containers]] declaration it backs. Live tier against the real
state row; docker is never touched."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import text

from domovoi.db.session import engine
from domovoi.plugins_runtime.manifest import parse_manifest_dir
from domovoi.sdk import ContainerExpectation

from domovoi_plugin_kiwix import guard, server

from tests.conftest import make_settings, requires_db

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def test_the_manifest_declares_the_server_container() -> None:
    (decl,) = parse_manifest_dir(PLUGIN_ROOT).containers
    assert (decl.id, decl.name, decl.required) == ("server", "domovoi-kiwix", True)
    assert decl.image == make_settings().image_tag and decl.pinned


@pytest.fixture(autouse=True)
def _fresh_flags(monkeypatch):
    monkeypatch.setattr(server, "_RECONCILING", 0)
    monkeypatch.setattr(server, "_CONVERGED_ONCE", True)


async def _set_row(**fields) -> None:
    sets = ", ".join(f"{k} = :{k}" for k in fields)
    async with engine.begin() as conn:
        await conn.execute(text(f"UPDATE plugin_kiwix.kiwix_server SET {sets} WHERE id = 1"), fields)


@requires_db
async def test_unmanaged_is_not_watched(live_sdk) -> None:
    live_sdk.config = make_settings(manage_server=False)
    assert (await guard.expectation(live_sdk)).state == "unmanaged"


@requires_db
async def test_busy_until_the_first_reconcile(live_sdk, monkeypatch) -> None:
    monkeypatch.setattr(server, "_CONVERGED_ONCE", False)
    assert (await guard.expectation(live_sdk)).busy


@requires_db
async def test_no_archives_yet_is_stopped_on_purpose(live_sdk) -> None:
    await server.ensure_row(live_sdk)
    await _set_row(status="no_archives", desired_state="running")
    exp = await guard.expectation(live_sdk)
    assert isinstance(exp, ContainerExpectation) and exp.state == "stopped" and not exp.busy


@requires_db
async def test_reports_what_it_last_created_and_waits_for_a_recreate(live_sdk) -> None:
    await server.ensure_row(live_sdk)
    await _set_row(container_name="domovoi-kiwix", image_tag="ghcr.io/kiwix/kiwix-serve:3.7",
                   desired_state="running", status="online")
    live_sdk.config = make_settings(image_tag="ghcr.io/kiwix/kiwix-serve:3.7")
    exp = await guard.expectation(live_sdk)
    assert (exp.name, exp.image, exp.state, exp.busy) == (
        "domovoi-kiwix", "ghcr.io/kiwix/kiwix-serve:3.7", "running", False)
    live_sdk.config = make_settings(image_tag="ghcr.io/kiwix/kiwix-serve:3.8")
    exp = await guard.expectation(live_sdk)
    assert exp.image == "ghcr.io/kiwix/kiwix-serve:3.7" and exp.busy
    assert exp.pulling == "ghcr.io/kiwix/kiwix-serve:3.8"


@requires_db
async def test_stopped_on_purpose(live_sdk) -> None:
    await server.ensure_row(live_sdk)
    await _set_row(desired_state="stopped")
    assert (await guard.expectation(live_sdk)).state == "stopped"
