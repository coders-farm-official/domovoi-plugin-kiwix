"""This house's Docker names for the Kiwix server (names.py; Domovoi SDK 1.27).

* An older core: the setting's name, and the server's shape (its ``docker
  run`` and its signature) exactly as before.
* Upgrade: the house's server under the bare name is adopted as it is:
  same name, no label added, the same signature, so it is not recreated.
* A second house on the same machine leaves the first one's server alone:
  its own suffixed, labelled name, and its uninstall removes only its own.
* Unsettled (identity unknown, Docker not answering): nothing is decided,
  created, stopped or removed.

The context stands in for the core's ``PluginContext`` (its SDK 1.27 calls,
with the core's rules); the shape check keeps it in step with the real one.
The real ``domovoi.docker_names.under`` / ``opaque`` judge the mount.
"""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from typing import Any

import pytest

from domovoi_plugin_kiwix import names, provision, server, uninstall
from tests.conftest import make_settings, requires_db

docker_names = pytest.importorskip(
    "domovoi.docker_names", reason="per-house Docker names need Domovoi SDK 1.27")

SFX = "1a2b3c4d"
OTHER = "9f8e7d6c"
BARE = "domovoi-kiwix"
HOME = {"org.domovoi.home": "0123456789ab",
        "org.domovoi.home-dir": "/home/h/.domovoi"}


class FakeCtx:
    """The core's SDK 1.27 ``ctx`` calls, decisions kept in memory."""

    def __init__(self, suffix: str | None = SFX) -> None:
        self.suffix = suffix
        self.decisions: dict[str, tuple[bool, tuple[str, ...]]] = {}
        self.adopt_calls: list[tuple[tuple[str, ...], bool, str | None]] = []

    def _require(self) -> str:
        if self.suffix is None:
            raise docker_names.IdentityUnknown("the house's identity isn't known yet")
        return self.suffix

    def _adopted(self) -> set[str]:
        return {b for ok, bases in self.decisions.values() if ok for b in bases}

    def docker_name(self, base: str) -> str:
        sfx = self._require()
        return base if base in self._adopted() else f"{base}-{sfx}"

    def docker_labels(self) -> dict[str, str]:
        # The core adds the home stamp once it knows it (wf/160).
        return {docker_names.HOUSE_LABEL: self._require(), **HOME}

    @property
    def house_suffix(self) -> str | None:
        return self.suffix

    async def adopt_legacy(self, bases, ours, *, group=None) -> bool:
        self.adopt_calls.append((tuple(bases), bool(ours), group))
        self._require()
        g = group or bases[0]
        self.decisions.setdefault(g, (bool(ours), tuple(bases)))
        return self.decisions[g][0]

    def legacy_decision(self, group: str) -> bool | None:
        if self.suffix is None:
            return None
        d = self.decisions.get(group)
        return None if d is None else d[0]

    def docker_owned(self, name: str, labels: dict[str, str] | None = None) -> bool:
        if self.suffix is None:
            return False
        house = (labels or {}).get(docker_names.HOUSE_LABEL)
        if house:
            return house == self.suffix
        return name in self._adopted()


class OldCoreCtx:
    """A core before SDK 1.27: none of the calls."""


@pytest.fixture(autouse=True)
def _unbound():
    names.bind(None)
    yield
    names.bind(None)
    server.end_uninstall()          # uninstall.run() leaves the plugin "going"


def test_the_fake_context_matches_the_core():
    from domovoi.plugins_runtime.loader import PluginContext

    for name in ("docker_name", "docker_labels", "adopt_legacy", "legacy_decision",
                 "docker_owned"):
        real = inspect.signature(getattr(PluginContext, name))
        fake = inspect.signature(getattr(FakeCtx, name))
        assert list(real.parameters) == list(fake.parameters), name
    assert isinstance(inspect.getattr_static(PluginContext, "house_suffix"), property)


# ─── Docker, faked ─────────────────────────────────────────────────────────

def _container(folder: Path | str, *, labels: dict[str, str] | None = None,
               port: str = "9467") -> dict[str, Any]:
    return {
        "labels": dict(labels or {}),
        "mounts": [{"Type": "bind", "Source": str(folder), "Destination": "/data"}],
        "ports": {"8080/tcp": [{"HostIp": "", "HostPort": port}]},
    }


class Docker:
    """Stands in for provision._run_docker: answers from ``containers``,
    records every call, runs nothing."""

    def __init__(self, containers: dict[str, dict[str, Any]] | None = None, *,
                 ps: str = "", down: bool = False) -> None:
        self.containers = containers or {}
        self.ps = ps
        self.down = down
        self.calls: list[tuple[str, ...]] = []

    async def __call__(self, *args: str, timeout: float = 60.0):
        self.calls.append(args)
        if self.down:
            return 1, "", "Cannot connect to the Docker daemon. Is the docker daemon running?\n"
        if args[:1] == ("inspect",):
            info = self.containers.get(args[-1])
            if info is None:
                return 1, "", f"Error: No such container: {args[-1]}\n"
            if "-f" in args:                    # provision.container_state
                return 0, "running|2026-11-01T10:00:00.000000000Z\n", ""
            return 0, json.dumps(info), ""
        if args[:2] == ("ps", "-a"):
            return 0, self.ps, ""
        return 0, "", ""

    def acting(self) -> list[tuple[str, ...]]:
        verbs = {"run", "rm", "stop", "start", "rename"}
        return [c for c in self.calls if c[0] in verbs]


@pytest.fixture
def zims(tmp_path) -> Path:
    d = tmp_path / "zims"
    d.mkdir()
    (d / "wikipedia_en_top.zim").write_bytes(b"zim")
    return d


class _Sdk:
    def __init__(self, zim_dir: Path, **cfg: Any) -> None:
        self.config = make_settings(zim_dir=str(zim_dir), **cfg)


def _row(zim_dir: Path, **over: Any) -> dict[str, Any]:
    """This house's record of the server it created (1.4.x)."""
    row = {"container_name": BARE, "http_port": 9467,
           "zims_signature": provision.signature(
               image="ghcr.io/kiwix/kiwix-serve:3.8.2", http_port=9467, zim_dir=str(zim_dir))}
    row.update(over)
    return row


# ─── an older core ─────────────────────────────────────────────────────────

def test_without_labels_the_shape_is_what_it_was(zims):
    kw = {"image": "ghcr.io/kiwix/kiwix-serve:3.8.2", "http_port": 9467,
          "zim_dir": str(zims), "memory_mb": 512}
    assert provision.signature(**kw) == provision.signature(**kw, labels={})
    assert "house=" not in provision.signature(**kw)
    run = {"name": BARE, "image": kw["image"], "http_port": 9467, "root": str(zims),
           "zims": [("a.zim", 1)], "user": None}
    assert provision.run_args(**run) == provision.run_args(**run, labels={})
    assert docker_names.HOUSE_LABEL not in " ".join(provision.run_args(**run))


async def test_an_older_core_keeps_the_setting_name(zims):
    names.bind(OldCoreCtx())
    assert not names.supported()
    assert names.container_name(BARE) == BARE
    assert names.labels(BARE) == {}
    assert names.owned(BARE, {}) is True
    assert await names.ensure(_Sdk(zims), _row(zims)) == BARE


# ─── upgrade: the house's server is kept as it is ───────────────────────────

async def test_the_houses_server_is_adopted_unchanged(zims, monkeypatch):
    """The owner's house: the Library's server under the exact bare name,
    serving this house's archive folder on the port this house recorded."""
    ctx = FakeCtx()
    names.bind(ctx)
    docker = Docker({BARE: _container(zims)})
    monkeypatch.setattr(provision, "_run_docker", docker)
    assert await names.ensure(_Sdk(zims), _row(zims)) == BARE
    assert ctx.adopt_calls == [((BARE, f"{BARE}-previous"), True, "kiwix")]
    assert names.labels(BARE) == {}
    assert docker.acting() == []


async def test_a_folder_docker_cannot_name_is_a_doubt(zims, monkeypatch):
    """Docker Desktop's WSL bind-mount form doesn't say which folder it is.
    Two houses that both ran the older plugin on one Docker Desktop both have
    a record of the bare server on the default port: no."""
    names.bind(FakeCtx())
    opaque = "/run/desktop/mnt/host/wsl/docker-desktop-bind-mounts/Ubuntu/0123abcd"
    monkeypatch.setattr(provision, "_run_docker", Docker({BARE: _container(opaque)}))
    assert await names.ensure(_Sdk(zims), _row(zims)) == f"{BARE}-{SFX}"


@requires_db
async def test_an_upgraded_house_converges_without_recreating(live_sdk, monkeypatch, tmp_path):
    """The whole pass with the real provisioning: a server created before
    the upgrade is "ok" after it (no rm, no run, same signature)."""
    zim_dir = tmp_path / "lib"
    zim_dir.mkdir()
    (zim_dir / "wikipedia_en_top.zim").write_bytes(b"zim")
    live_sdk.config = make_settings(zim_dir=str(zim_dir))
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    await server.ensure_row(live_sdk)
    await server.set_desired_state(live_sdk, "running")
    docker = Docker({})
    monkeypatch.setattr(provision, "_run_docker", docker)
    assert await server.reconcile(live_sdk) == "created"          # before: SDK < 1.27
    sig = (await server.read_row(live_sdk))["zims_signature"]

    ctx = FakeCtx()
    names.bind(ctx)
    docker = Docker({BARE: _container(zim_dir)})
    monkeypatch.setattr(provision, "_run_docker", docker)
    assert await server.reconcile(live_sdk) == "ok"
    assert docker.acting() == []
    row = await server.read_row(live_sdk)
    assert row["zims_signature"] == sig and row["container_name"] == BARE
    assert ctx.legacy_decision("kiwix") is True


# ─── not this house's: a second house leaves the first one's alone ────────

@pytest.mark.parametrize("why", ["no record", "other port", "other folder",
                                 "other house's label", "nothing there"])
async def test_a_server_that_isnt_this_houses_is_not_adopted(zims, tmp_path, monkeypatch, why):
    names.bind(FakeCtx())
    containers = {BARE: _container(zims)}
    row = _row(zims)
    if why == "no record":
        row = _row(zims, zims_signature=None)
    elif why == "other port":
        containers = {BARE: _container(zims, port="9468")}
    elif why == "other folder":
        other = tmp_path / "someone-elses"
        other.mkdir()
        containers = {BARE: _container(other)}
    elif why == "other house's label":
        containers = {BARE: _container(zims, labels={docker_names.HOUSE_LABEL: OTHER})}
    else:
        containers = {}
    monkeypatch.setattr(provision, "_run_docker", Docker(containers))
    assert await names.ensure(_Sdk(zims), row) == f"{BARE}-{SFX}"
    assert names.labels(f"{BARE}-{SFX}") == {docker_names.HOUSE_LABEL: SFX, **HOME}


async def test_a_second_house_creates_only_its_own(zims, tmp_path, monkeypatch):
    names.bind(FakeCtx())
    other = tmp_path / "first-house"
    other.mkdir()
    docker = Docker({BARE: _container(other)})
    monkeypatch.setattr(provision, "_run_docker", docker)
    name = await names.ensure(_Sdk(zims), None)
    await provision.create_container(name=name, image="ghcr.io/kiwix/kiwix-serve:3.8.2",
                                     http_port=9468, zim_dir=str(zims),
                                     labels=names.labels(name))
    run = docker.acting()[-1]
    assert run[run.index("--name") + 1] == f"{BARE}-{SFX}"
    assert f"{docker_names.HOUSE_LABEL}={SFX}" in run
    for k, v in HOME.items():                # every label the core stamps (DKR-P1)
        assert f"{k}={v}" in run
    assert not any(c for c in docker.acting() if BARE in c)


async def test_a_second_houses_uninstall_removes_only_its_own(stub_sdk, zims, tmp_path,
                                                               monkeypatch):
    """Both houses' servers are listed under the plugin's names; only this
    house's (its label) is removed, never the first house's bare one."""
    names.bind(FakeCtx())
    stub_sdk.config = make_settings(zim_dir=str(zims))
    other = tmp_path / "first-house"
    other.mkdir()
    mine = f"{BARE}-{SFX}"
    docker = Docker({BARE: _container(other)},
                    ps=f"{BARE}|\n{mine}|{docker_names.HOUSE_LABEL}={SFX}\n")
    monkeypatch.setattr(provision, "_run_docker", docker)
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    await uninstall.run(stub_sdk, "keep")
    assert docker.acting() == [("rm", "-f", mine)]


async def test_an_adopted_houses_uninstall_removes_its_bare_server(stub_sdk, zims, monkeypatch):
    ctx = FakeCtx()
    ctx.decisions["kiwix"] = (True, tuple(names.bases(BARE)))
    names.bind(ctx)
    stub_sdk.config = make_settings(zim_dir=str(zims))
    docker = Docker({BARE: _container(zims)}, ps=f"{BARE}|\n{BARE}-previous|\n")
    monkeypatch.setattr(provision, "_run_docker", docker)
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    await uninstall.run(stub_sdk, "keep")
    assert docker.acting() == [("rm", "-f", BARE, f"{BARE}-previous")]


# ─── not settled: nothing is decided or touched ─────────────────────────────

async def test_an_unknown_identity_decides_and_touches_nothing(zims, monkeypatch):
    ctx = FakeCtx(suffix=None)
    names.bind(ctx)
    docker = Docker({BARE: _container(zims)})
    monkeypatch.setattr(provision, "_run_docker", docker)
    with pytest.raises(names.NotSettled):
        await names.ensure(_Sdk(zims), _row(zims))
    with pytest.raises(names.NotSettled):
        names.container_name(BARE)
    assert ctx.decisions == {} and ctx.adopt_calls == []
    assert docker.calls == []           # said at once: no look, no wait


_SOCK_GONE = ("failed to connect to the docker API at unix:///var/run/docker.sock; check if "
              "the path is correct and if the daemon is running: dial unix "
              "/var/run/docker.sock: connect: no such file or directory\n")


async def test_a_missing_docker_socket_is_not_an_empty_machine(zims, monkeypatch):
    ctx = FakeCtx()
    names.bind(ctx)

    async def sock_gone(*args, timeout=60.0):
        return 1, "", _SOCK_GONE

    monkeypatch.setattr(provision, "_run_docker", sock_gone)
    with pytest.raises(names.NotSettled):
        await names.ensure(_Sdk(zims), _row(zims))
    assert ctx.decisions == {} and ctx.adopt_calls == []


async def test_a_no_is_recorded_only_once_docker_answered(zims, monkeypatch):
    ctx = FakeCtx()
    names.bind(ctx)
    calls = []

    async def no_daemon(*args, timeout=60.0):
        calls.append(args)
        if args[:1] == ("inspect",):
            return 1, "", f"Error: No such container: {args[-1]}\n"
        return 1, "", "Cannot connect to the Docker daemon\n"

    monkeypatch.setattr(provision, "_run_docker", no_daemon)
    with pytest.raises(names.NotSettled):
        await names.ensure(_Sdk(zims), _row(zims))
    assert ctx.adopt_calls == [] and ("version", "--format", "{{.Server.Version}}") in calls


async def test_unsettled_uninstall_removes_nothing(stub_sdk, zims, monkeypatch):
    names.bind(FakeCtx(suffix=None))
    stub_sdk.config = make_settings(zim_dir=str(zims))
    docker = Docker({BARE: _container(zims)}, ps=f"{BARE}|\n")
    monkeypatch.setattr(provision, "_run_docker", docker)
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    with pytest.raises(uninstall.CleanupError, match="none was removed"):
        await uninstall.run(stub_sdk, "keep")
    assert docker.acting() == []


async def test_the_guard_is_never_pointed_at_a_declined_bare_server(stub_sdk, monkeypatch):
    """This house declined the bare name, and its row still records it (its
    own server not made yet): the guard watches this house's name, never
    the other house's container."""
    from domovoi_plugin_kiwix import guard

    names.bind(FakeCtx())
    names._CTX.decisions["kiwix"] = (False, tuple(names.bases(BARE)))

    async def row(_sdk):
        return {"container_name": BARE, "image_tag": str(stub_sdk.config.image_tag),
                "desired_state": "running", "status": "error"}

    monkeypatch.setattr(server, "read_row", row)
    monkeypatch.setattr(server, "converged_once", lambda: True)
    exp = await guard.expectation(stub_sdk)
    assert exp.name == f"{BARE}-{SFX}"


async def test_unsettled_guard_does_not_watch(stub_sdk):
    from domovoi_plugin_kiwix import guard

    names.bind(FakeCtx(suffix=None))
    exp = await guard.expectation(stub_sdk)
    assert "settled" in (exp.reason or "")


@requires_db
async def test_unsettled_reconcile_waits(live_sdk, monkeypatch, tmp_path):
    zim_dir = tmp_path / "lib"
    zim_dir.mkdir()
    (zim_dir / "a.zim").write_bytes(b"zim")
    live_sdk.config = make_settings(zim_dir=str(zim_dir))
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    await server.ensure_row(live_sdk)
    await server.set_desired_state(live_sdk, "running")
    docker = Docker({})
    monkeypatch.setattr(provision, "_run_docker", docker)
    names.bind(FakeCtx(suffix=None))
    assert await server.reconcile(live_sdk) == "waiting"
    assert docker.acting() == []
    assert "waiting" in ((await server.read_row(live_sdk))["last_error"] or "")
