"""The uninstall hook (Domovoi SDK 1.22, ``ctx.on_uninstall``; uninstall.py).

Docker is faked throughout (``provision._run_docker`` records the calls):
no container on this machine is touched. Books (``.zim`` files in the
archive folder) are never deleted, on keep or on purge."""

from __future__ import annotations

import asyncio
import inspect
from pathlib import Path

import pytest
from sqlalchemy import text

from domovoi import bootstrap
from domovoi.db.session import engine
from domovoi.plugins_runtime import loader as core_loader
from domovoi.plugins_runtime.manifest import parse_manifest_dir
from domovoi.plugins_runtime.workers import WORKERS

from domovoi_plugin_kiwix import core, provision, server, uninstall

from tests.conftest import make_settings, requires_db

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
LOADER = core_loader.LOADER
# The hook is SDK 1.22 (Domovoi 1.5.0) and additive: on an older core the
# tests that drive it through the core's loader have nothing to drive, and
# the plugin uninstalls as before (test_register_needs_no_hook_on_an_older_core).
HOOK_CORE = hasattr(core_loader, "CleanupContext")
needs_hook_core = pytest.mark.skipif(
    not HOOK_CORE, reason="core before SDK 1.22: no uninstall hook")
_REAL_RUN_DOCKER = provision._run_docker


@pytest.fixture(autouse=True)
def _live_again():
    """The flag is process-wide: every test starts and ends with a live plugin."""
    server.end_uninstall()
    yield
    server.end_uninstall()


class FakeDocker:
    """Stands in for provision._run_docker: records the args, answers from
    ``answers`` (first matching prefix wins), never runs docker."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []
        self.answers: dict[tuple[str, ...], tuple[int, str, str]] = {}
        self.raise_on: tuple[str, ...] | None = None
        self.exc: BaseException | None = None

    async def __call__(self, *args: str, timeout: float = 60.0):
        self.calls.append(args)
        if self.raise_on is not None and args[: len(self.raise_on)] == self.raise_on:
            raise self.exc  # type: ignore[misc]
        for prefix, answer in self.answers.items():
            if args[: len(prefix)] == prefix:
                return answer
        return 0, "", ""


@pytest.fixture
def docker(monkeypatch):
    fake = FakeDocker()
    monkeypatch.setattr(provision, "_run_docker", fake)
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    return fake


@pytest.fixture
def library(stub_sdk):
    """An archive folder with two books and two unfinished downloads."""
    root = Path(stub_sdk.config.zim_dir)
    incoming = root / provision.INCOMING_DIRNAME
    incoming.mkdir(parents=True)
    (root / "wikipedia_en_all.zim").write_bytes(b"book")
    (root / "ifixit_en_all.zim").write_bytes(b"book")
    (incoming / "wiktionary_en_all.zim.part").write_bytes(b"half")
    (incoming / "wikimed_en_all.zim.part").write_bytes(b"half")
    return root


def _books(root: Path) -> list[str]:
    return sorted(p.name for p in root.glob("*.zim"))


# ─── keep / purge ─────────────────────────────────────────────────────────

async def test_keep_removes_the_server_and_leaves_everything_else(stub_sdk, docker, library):
    # The swap's leftover is there (and maybe running) too; a near-name isn't ours.
    docker.answers[("ps",)] = (
        0, "domovoi-kiwix\ndomovoi-kiwix-previous\ndomovoi-kiwix-old\n", "")
    await uninstall.run(stub_sdk, "keep")
    ps, *looks, rm = docker.calls
    assert all(c[0] == "inspect" for c in looks)      # each one's labels, as JSON
    assert ps[:2] == ("ps", "-a")
    assert "name=domovoi-kiwix" in ps and "name=domovoi-kiwix-previous" in ps
    assert rm == ("rm", "-f", "domovoi-kiwix", "domovoi-kiwix-previous")
    assert _books(library) == ["ifixit_en_all.zim", "wikipedia_en_all.zim"]
    assert len(list((library / ".incoming").glob("*.part"))) == 2


async def test_purge_also_deletes_unfinished_downloads_never_books(stub_sdk, docker, library):
    docker.answers[("ps",)] = (0, "domovoi-kiwix\n", "")
    (library / ".incoming" / "notes.txt").write_text("mine", encoding="utf-8")
    await uninstall.run(stub_sdk, "purge")
    assert ("rm", "-f", "domovoi-kiwix") in docker.calls
    assert _books(library) == ["ifixit_en_all.zim", "wikipedia_en_all.zim"]
    assert list((library / ".incoming").glob("*.part")) == []
    # Anything else in the staging folder is left, and so is the folder.
    assert (library / ".incoming" / "notes.txt").exists()


async def test_purge_removes_an_emptied_staging_folder(stub_sdk, docker, library):
    await uninstall.run(stub_sdk, "purge")
    assert not (library / ".incoming").exists()
    assert _books(library) == ["ifixit_en_all.zim", "wikipedia_en_all.zim"]


async def test_nothing_running_means_no_rm(stub_sdk, docker):
    await uninstall.run(stub_sdk, "keep")
    assert [c[0] for c in docker.calls] == ["ps"]


async def test_a_core_container_name_is_never_touched(stub_sdk, docker):
    stub_sdk.config = make_settings(container_name="domovoi-postgres",
                                    zim_dir=stub_sdk.config.zim_dir)
    docker.answers[("ps",)] = (0, "domovoi-postgres\n", "")
    await uninstall.run(stub_sdk, "keep")
    assert not any("domovoi-postgres" in a for c in docker.calls for a in c)


@requires_db
async def test_the_row_name_is_removed_too(live_sdk, docker, tmp_path):
    """The setting was changed since the server was created under another name."""
    live_sdk.config = make_settings(container_name="kiwix-new", zim_dir=str(tmp_path / "z"))
    await server.ensure_row(live_sdk)
    async with engine.begin() as conn:
        await conn.execute(text(
            "UPDATE plugin_kiwix.kiwix_server SET container_name = 'domovoi-kiwix' WHERE id = 1"))
    docker.answers[("ps",)] = (0, "domovoi-kiwix\n", "")
    await uninstall.run(live_sdk, "keep")
    assert docker.calls[-1] == ("rm", "-f", "domovoi-kiwix")


def test_the_docker_calls_fit_the_core_budget():
    u = uninstall
    assert u.SETTLE_SEC + 5 + 5 + u.LIST_SEC + u.RM_SEC + u.FILES_SEC < 180


# ─── docker failures ──────────────────────────────────────────────────────

async def test_docker_not_running_is_a_plain_failure(stub_sdk, docker, library):
    docker.answers[("ps",)] = (
        1, "", "Cannot connect to the Docker daemon. Is the docker daemon running?\n")
    with pytest.raises(uninstall.CleanupError, match="Docker isn't running or can't be reached"):
        await uninstall.run(stub_sdk, "purge")
    # The files are still dealt with: they don't need Docker.
    assert list((library / ".incoming").glob("*.part")) == []
    assert _books(library) == ["ifixit_en_all.zim", "wikipedia_en_all.zim"]


async def test_a_docker_timeout_is_a_plain_failure(stub_sdk, docker):
    docker.answers[("ps",)] = (0, "domovoi-kiwix\n", "")
    docker.raise_on = ("rm",)
    docker.exc = asyncio.TimeoutError()
    with pytest.raises(uninstall.CleanupError, match="docker rm did not finish within 45 seconds"):
        await uninstall.run(stub_sdk, "keep")


async def test_no_docker_cli_fails_for_a_managed_server(stub_sdk, docker, monkeypatch):
    monkeypatch.setattr(provision, "docker_available", lambda: False)
    with pytest.raises(uninstall.CleanupError, match="docker command was not found"):
        await uninstall.run(stub_sdk, "keep")
    assert docker.calls == []


async def test_no_docker_cli_and_an_external_server_is_nothing_to_do(stub_sdk, docker, monkeypatch):
    monkeypatch.setattr(provision, "docker_available", lambda: False)
    stub_sdk.config = make_settings(manage_server=False, zim_dir=stub_sdk.config.zim_dir)
    await uninstall.run(stub_sdk, "purge")
    assert docker.calls == []


async def test_the_real_runner_kills_docker_when_cancelled(monkeypatch):
    killed: list[bool] = []

    class _Proc:
        returncode = None

        async def communicate(self):
            await asyncio.sleep(3600)

        def kill(self):
            killed.append(True)

        async def wait(self):
            return -9

    async def fake_exec(*args, **kwargs):
        return _Proc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    task = asyncio.ensure_future(_REAL_RUN_DOCKER("run", "-d", timeout=3600))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert killed == [True]


# ─── nothing brings the server back ───────────────────────────────────────

async def test_no_reconcile_runs_once_uninstall_began(monkeypatch):
    ran: list[bool] = []

    async def fake_reconcile(sdk):
        ran.append(True)
        return "created"

    monkeypatch.setattr(server, "_reconcile", fake_reconcile)
    server.begin_uninstall()
    assert await server.reconcile(object()) == "uninstalling"
    assert await server.refresh(object()) is None
    server.refresh_soon(object(), reason="api_start")
    assert not server._BACKGROUND
    assert ran == []


async def test_settle_cancels_a_background_refresh(stub_sdk, docker, monkeypatch):
    started = asyncio.Event()

    async def slow_refresh(sdk):
        started.set()
        await asyncio.sleep(3600)       # a cold pull that takes minutes

    monkeypatch.setattr(server, "refresh", slow_refresh)
    server.refresh_soon(stub_sdk, reason="api_start")
    (task,) = server._BACKGROUND
    await started.wait()

    await uninstall.run(stub_sdk, "keep")

    assert task.cancelled()
    assert docker.calls[0][0] == "ps"


async def test_settle_waits_for_then_cancels_a_running_reconcile(stub_sdk, docker, monkeypatch):
    inside = asyncio.Event()
    finished: list[str] = []

    async def stuck_reconcile(sdk):
        inside.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            finished.append("cancelled")
            raise
        return "created"

    monkeypatch.setattr(server, "_reconcile", stuck_reconcile)
    monkeypatch.setattr(uninstall, "SETTLE_SEC", 0.2)
    holder = asyncio.ensure_future(server.reconcile(stub_sdk))
    await inside.wait()

    await uninstall.run(stub_sdk, "keep")

    assert finished == ["cancelled"] and holder.cancelled()
    assert not server.reconciling()


@requires_db
async def test_a_pass_already_running_never_creates_the_container(live_sdk, monkeypatch, tmp_path):
    """The flag is read again just before the step that creates or starts it."""
    zims = tmp_path / "zims"
    zims.mkdir()
    (zims / "wikipedia_en_all.zim").write_bytes(b"book")
    live_sdk.config = make_settings(zim_dir=str(zims))
    await server.ensure_row(live_sdk)
    async with engine.begin() as conn:
        await conn.execute(text(
            "UPDATE plugin_kiwix.kiwix_server SET desired_state = 'running' WHERE id = 1"))
    ensured: list[bool] = []
    real_zim_set = provision.zim_set

    def zim_set(zim_dir):
        server.begin_uninstall()        # the hook starts right here
        return real_zim_set(zim_dir)

    async def fake_ensure(**kw):
        ensured.append(True)
        return "created", "sig"

    monkeypatch.setattr(provision, "docker_available", lambda: True)
    monkeypatch.setattr(provision, "zim_set", zim_set)
    monkeypatch.setattr(provision, "ensure_container", fake_ensure)

    assert await server.reconcile(live_sdk) == "uninstalling"
    assert ensured == []


async def test_the_guard_stops_expecting_the_container(stub_sdk):
    from domovoi.sdk.containers import UNMANAGED

    from domovoi_plugin_kiwix import guard

    server.begin_uninstall()
    exp = await guard.expectation(stub_sdk)
    assert exp.state == UNMANAGED and "uninstalled" in (exp.reason or "")


# ─── register(): live and cleanup-only ────────────────────────────────────

@needs_hook_core
async def test_cleanup_only_register_registers_the_hook_and_nothing_else(tmp_path, monkeypatch):
    from domovoi.events import EVENTS
    from domovoi.plugins_runtime.config_bridge import PLUGIN_CONFIG
    from domovoi.sdk.facade import build_sdk

    from domovoi_plugin_kiwix import history

    async def no_docker(*a, **k):
        raise AssertionError("register() ran docker")

    followed: list[bool] = []
    monkeypatch.setattr(provision, "_run_docker", no_docker)
    monkeypatch.setattr(history, "follow_forget", lambda sdk: followed.append(True))
    sdk = build_sdk("kiwix", version="1.4.5", data_dir=tmp_path / "data")
    ctx = core_loader.CleanupContext("kiwix", sdk)
    server.begin_uninstall()
    try:
        core.register(ctx)
        assert len(ctx.uninstall_callbacks) == 1
        assert ctx.handlers == [] and ctx.workers == [] and ctx.routers == []
        assert ctx.containers == {} and ctx.capabilities == []
        assert followed == []           # no event subscription
        assert WORKERS.hook_names("kiwix") == [] and WORKERS.worker_names("kiwix") == {}
        assert ctx.sdk.config is not None
        assert server.uninstalling()    # a cleanup load never re-arms
    finally:
        sdk.teardown()
        PLUGIN_CONFIG.unregister("kiwix")
    assert EVENTS is not None


def _ran() -> dict:
    """A core that asks (R7F-PLUGRUN-1) is told this plugin's code ran here
    before, as it had on a real house: a cleanup-only load is never a
    plugin's first run."""
    params = inspect.signature(LOADER.uninstall_cleanup).parameters
    return {"has_run": True} if "has_run" in params else {}


#: What Docker says about the claim volume of the house the fixture below makes.
_OUR_CLAIM = (0, '{"labels":{"org.domovoi.house":"1a2b3c4d"}}', "")


@pytest.fixture
def upgraded_house():
    """On a core with per-house Docker names (SDK 1.27): a house that adopted
    its server under the bare name on its upgrade (names.py), the way the
    owner's house does. Nothing on an older core."""
    try:
        from domovoi import docker_names
    except ImportError:
        yield
        return
    from domovoi_plugin_kiwix import names

    docker_names.set_for_tests(
        "1a2b3c4d-0000-4000-8000-000000000000",
        {(docker_names.plugin_owner("kiwix"), names.GROUP):
         (True, tuple(names.bases("domovoi-kiwix")))})
    yield
    docker_names.reset_for_tests()


@needs_hook_core
@requires_db
async def test_disabled_plugin_cleanup_through_the_core(docker, upgraded_house):
    bootstrap.register_nvidia_dlls()
    docker.answers[("ps",)] = (0, "domovoi-kiwix\n", "")
    docker.answers[("volume", "inspect")] = _OUR_CLAIM
    result = await LOADER.uninstall_cleanup(
        "kiwix", "purge", declared=True, install_dir=PLUGIN_ROOT, **_ran())
    assert result is not None and result.ok, result
    assert ("rm", "-f", "domovoi-kiwix") in docker.calls
    assert "kiwix" not in LOADER.loaded


@needs_hook_core
@requires_db
async def test_enabled_plugin_cleanup_through_the_core(docker, upgraded_house):
    bootstrap.register_nvidia_dlls()
    manifest = parse_manifest_dir(PLUGIN_ROOT)
    server.begin_uninstall()                       # left over from an earlier uninstall
    await LOADER.load_plugin(slug="kiwix", install_dir=PLUGIN_ROOT, manifest=manifest,
                             update_registry_status=False)
    assert not server.uninstalling()               # a live register() is live
    docker.answers[("ps",)] = (0, "domovoi-kiwix\n", "")
    docker.answers[("volume", "inspect")] = _OUR_CLAIM
    result = await LOADER.uninstall_cleanup(
        "kiwix", "keep", declared=True, install_dir=PLUGIN_ROOT, **_ran())
    assert result is not None and result.ok, result
    assert ("rm", "-f", "domovoi-kiwix") in docker.calls
    assert docker.calls[-1][:2] == ("volume", "rm")        # the claim goes last
    assert "kiwix" not in LOADER.loaded
    assert WORKERS.worker_names("kiwix") == {}


@needs_hook_core
@requires_db
async def test_a_docker_failure_reaches_the_admin(docker, upgraded_house):
    bootstrap.register_nvidia_dlls()
    docker.answers[("ps",)] = (1, "", "error during connect: the daemon is gone\n")
    result = await LOADER.uninstall_cleanup(
        "kiwix", "keep", declared=True, install_dir=PLUGIN_ROOT, **_ran())
    assert result is not None and not result.ok
    assert "Docker isn't running or can't be reached" in result.error


# ─── the manifest ─────────────────────────────────────────────────────────

@needs_hook_core
def test_the_manifest_declares_the_hook_and_its_lines():
    from domovoi.plugins_runtime.manifest import uninstall_line_problem

    m = parse_manifest_dir(PLUGIN_ROOT)
    assert m.uninstall is not None and m.uninstall.hook is True
    for line in (m.uninstall.keep, m.uninstall.purge):
        assert line and uninstall_line_problem(line) is None
    assert "books" in m.uninstall.keep and "stay" in m.uninstall.keep
    assert "Books in your archive folder are kept" in m.uninstall.purge
    assert "plugin's own data folder" in m.uninstall.purge
    # Additive: the released bound stays, so older cores still install it.
    assert m.domovoi_api == ">=1.3,<2.0"
    assert m.containers                          # so the core gives it 180 s


async def test_an_unmanaged_server_under_the_setting_name_is_left_alone(stub_sdk, docker):
    """Manage off: a household's own Kiwix under that name isn't the plugin's."""
    stub_sdk.config = make_settings(manage_server=False, zim_dir=stub_sdk.config.zim_dir)
    docker.answers[("ps",)] = (0, "domovoi-kiwix\ndomovoi-kiwix-previous\n", "")
    await uninstall.run(stub_sdk, "keep")
    assert not any(c[0] == "rm" for c in docker.calls)


async def test_unmanaged_now_but_a_container_the_plugin_made_still_goes(live_sdk, docker, tmp_path):
    live_sdk.config = make_settings(container_name="domovoi-kiwix", zim_dir=str(tmp_path / "z"))
    await server.ensure_row(live_sdk)
    async with engine.begin() as conn:
        await conn.execute(text(
            "UPDATE plugin_kiwix.kiwix_server SET container_name = 'kiwix-made', managed = true, "
            "zims_signature = 'sig' WHERE id = 1"))
    live_sdk.config = make_settings(manage_server=False, container_name="domovoi-kiwix",
                                    zim_dir=str(tmp_path / "z"))
    docker.answers[("ps",)] = (0, "kiwix-made\ndomovoi-kiwix\n", "")
    await uninstall.run(live_sdk, "keep")
    assert docker.calls[-1] == ("rm", "-f", "kiwix-made")


def test_the_manifest_loads_on_any_core_and_keeps_its_released_bound():
    """Additive: the [uninstall] table rides along; a core before SDK 1.22
    parses the manifest and ignores the table (the compat tests load it on
    1.4.0, main and next)."""
    import tomllib

    raw = tomllib.loads((PLUGIN_ROOT / "domovoi-plugin.toml").read_text(encoding="utf-8"))
    assert raw["plugin"]["domovoi_api"] == ">=1.3,<2.0"
    table = raw["uninstall"]
    assert set(table) == {"hook", "keep", "purge"} and table["hook"] is True
    for key in ("keep", "purge"):
        line = table[key]
        assert 0 < len(line) <= 240 and "\n" not in line and "<" not in line
    assert parse_manifest_dir(PLUGIN_ROOT).slug == "kiwix"     # this core takes it


class _OldCoreCtx:
    """The ctx a core before SDK 1.22 hands register(): no on_uninstall and
    no cleanup_only. Every other call is recorded and does nothing."""

    def __init__(self, sdk, settings) -> None:
        self.sdk = sdk
        self._settings = settings
        self.calls: list[str] = []

    def add_config(self, model, fields) -> None:
        self.calls.append("add_config")
        self.sdk.config = self._settings

    def __getattr__(self, name: str):
        if name in ("on_uninstall", "cleanup_only"):
            raise AttributeError(name)
        if name.startswith(("add_", "on_")):
            return lambda *a, **k: self.calls.append(name)
        raise AttributeError(name)


async def test_register_needs_no_hook_on_an_older_core(stub_sdk, monkeypatch):
    """register() works on a ctx without on_uninstall (any core before 1.22):
    the full plugin registers, nothing about the hook is required."""
    async def no_docker(*a, **k):
        raise AssertionError("register() ran docker")

    monkeypatch.setattr(provision, "_run_docker", no_docker)
    server.begin_uninstall()
    ctx = _OldCoreCtx(stub_sdk, stub_sdk.config)
    assert not hasattr(ctx, "on_uninstall")
    core.register(ctx)
    for call in ("add_config", "add_handler", "add_worker", "add_startup_hook", "add_router"):
        assert call in ctx.calls, ctx.calls
    assert not server.uninstalling()        # a live load converges again
