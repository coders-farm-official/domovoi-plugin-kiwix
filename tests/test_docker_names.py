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

    def docker_volume_labels(self) -> dict[str, str]:
        return {docker_names.HOUSE_LABEL: self._require()}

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

    for name in ("docker_name", "docker_labels", "docker_volume_labels", "adopt_legacy", "legacy_decision",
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
                 ps: str = "", down: bool = False,
                 volumes: dict[str, dict[str, str]] | None = None,
                 create_keeps_labels: bool = True) -> None:
        self.containers = containers or {}
        self.volumes: dict[str, dict[str, str]] = volumes if volumes is not None else {}
        self.create_keeps_labels = create_keeps_labels
        self.ps = ps
        self.down = down
        self.calls: list[tuple[str, ...]] = []

    async def __call__(self, *args: str, timeout: float = 60.0):
        self.calls.append(args)
        if self.down:
            return 1, "", "Cannot connect to the Docker daemon. Is the docker daemon running?\n"
        if args[:2] == ("volume", "inspect"):
            vol = self.volumes.get(args[-1])
            if vol is None:
                return 1, "", f"Error: No such volume: {args[-1]}\n"
            return 0, json.dumps({"labels": vol or None}), ""
        if args[:2] == ("volume", "create"):
            labels = dict(a.split("=", 1) for i, a in enumerate(args) if args[i - 1] == "--label")
            # like Docker: creating one that exists succeeds and changes nothing
            self.volumes.setdefault(args[-1], labels if self.create_keeps_labels else {})
            return 0, args[-1], ""
        if args[:2] == ("volume", "rm"):
            self.volumes.pop(args[-1], None)
            return 0, "", ""
        if args[:1] == ("inspect",):
            info = self.containers.get(args[-1])
            if info is None:
                return 1, "", f"Error: No such container: {args[-1]}\n"
            if "{{json .Config.Labels}}" in args:   # uninstall: labels as JSON
                return 0, json.dumps(info["labels"] or None), ""
            if "-f" in args:                    # provision.container_state
                return 0, "running|2026-11-01T10:00:00.000000000Z\n", ""
            return 0, json.dumps(info), ""
        if args[:2] == ("ps", "-a"):
            return 0, self.ps, ""
        return 0, "", ""

    def acting(self) -> list[tuple[str, ...]]:
        verbs = {"run", "rm", "stop", "start", "rename"}
        return [c for c in self.calls if c[0] in verbs]

    def volume_calls(self) -> list[tuple[str, ...]]:
        return [c for c in self.calls if c[0] == "volume" and c[1] != "inspect"]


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
    docker = Docker({BARE: _container(other),
                     mine: _container(zims, labels={docker_names.HOUSE_LABEL: SFX})},
                    ps=f"{BARE}\n{mine}\n")
    monkeypatch.setattr(provision, "_run_docker", docker)
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    await uninstall.run(stub_sdk, "keep")
    assert docker.acting() == [("rm", "-f", mine)]


async def test_an_adopted_houses_uninstall_removes_its_bare_server(stub_sdk, zims, monkeypatch):
    ctx = FakeCtx()
    ctx.decisions["kiwix"] = (True, tuple(names.bases(BARE)))
    names.bind(ctx)
    stub_sdk.config = make_settings(zim_dir=str(zims))
    docker = Docker({BARE: _container(zims), f"{BARE}-previous": _container(zims)},
                    ps=f"{BARE}\n{BARE}-previous\n")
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
    docker = Docker({BARE: _container(zims)}, ps=f"{BARE}\n")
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


# ─── the claim: a record both houses can carry is not proof ────────────────

CLAIM = f"{BARE}-claim"


def _adopted_ctx(suffix: str = SFX) -> FakeCtx:
    ctx = FakeCtx(suffix=suffix)
    ctx.decisions["kiwix"] = (True, tuple(names.bases(BARE)))
    return ctx


def _theirs(volumes: dict[str, dict[str, str]] | None = None) -> dict[str, dict[str, str]]:
    return {CLAIM: {docker_names.HOUSE_LABEL: OTHER, "org.domovoi.plugin": "kiwix"}} \
        if volumes is None else volumes


async def test_adopting_makes_the_claim(zims, monkeypatch):
    ctx = FakeCtx()
    names.bind(ctx)
    docker = Docker({BARE: _container(zims)})
    monkeypatch.setattr(provision, "_run_docker", docker)
    assert await names.ensure(_Sdk(zims), _row(zims)) == BARE
    # labelled with the plugin and this house (a volume's labels: the house only)
    assert docker.volumes[CLAIM] == {"org.domovoi.plugin": "kiwix",
                                     docker_names.HOUSE_LABEL: SFX}
    assert ctx.legacy_decision("kiwix") is True


async def test_a_claim_that_is_another_houses_declines_the_adoption(zims, monkeypatch):
    """Both houses' records match the one old server: the claim says whose it is."""
    ctx = FakeCtx()
    names.bind(ctx)
    docker = Docker({BARE: _container(zims)}, volumes=_theirs())
    monkeypatch.setattr(provision, "_run_docker", docker)
    assert await names.ensure(_Sdk(zims), _row(zims)) == f"{BARE}-{SFX}"
    assert ctx.legacy_decision("kiwix") is False
    assert docker.volume_calls() == [] and docker.acting() == []


async def test_a_claim_won_in_a_race_is_read_back(zims, monkeypatch):
    """`docker volume create` on a name another house just made succeeds and
    keeps ITS labels: the second look decides."""
    ctx = FakeCtx()
    names.bind(ctx)
    docker = Docker({BARE: _container(zims)})
    real = docker.__call__

    async def racing(*args, timeout=60.0):
        if args[:2] == ("volume", "create"):
            docker.volumes[CLAIM] = {docker_names.HOUSE_LABEL: OTHER}
        return await real(*args, timeout=timeout)

    monkeypatch.setattr(provision, "_run_docker", racing)
    assert await names.ensure(_Sdk(zims), _row(zims)) == f"{BARE}-{SFX}"
    assert ctx.legacy_decision("kiwix") is False


async def test_docker_not_answering_settles_nothing_about_the_claim(zims, monkeypatch):
    ctx = FakeCtx()
    names.bind(ctx)
    inner = Docker({BARE: _container(zims)})

    async def volume_fails(*args, timeout=60.0):
        if args[:1] == ("volume",):
            return 1, "", "error during connect: the daemon is gone\n"
        return await inner(*args, timeout=timeout)

    monkeypatch.setattr(provision, "_run_docker", volume_fails)
    with pytest.raises(names.NotSettled):
        await names.ensure(_Sdk(zims), _row(zims))
    assert ctx.adopt_calls == []


async def test_a_house_adopted_before_the_claim_makes_it_on_its_first_action(zims, monkeypatch):
    """1.5.0 adopted without a claim: the first check creates it (first house to act)."""
    names.bind(_adopted_ctx())
    docker = Docker({BARE: _container(zims)})
    monkeypatch.setattr(provision, "_run_docker", docker)
    await names.guard(BARE)
    assert docker.volumes[CLAIM][docker_names.HOUSE_LABEL] == SFX


@pytest.mark.parametrize("name", [BARE, f"{BARE}-previous"])
async def test_nothing_is_acted_on_under_another_houses_claim(zims, monkeypatch, name):
    names.bind(_adopted_ctx())
    docker = Docker({BARE: _container(zims)}, volumes=_theirs())
    monkeypatch.setattr(provision, "_run_docker", docker)
    with pytest.raises(names.ClaimedElsewhere) as e:
        await names.guard(name)
    text = str(e.value)
    assert "belongs to another Domovoi house" in text and "Container name setting" in text
    assert OTHER not in text and SFX not in text         # no house's details
    assert docker.acting() == [] and docker.volume_calls() == []


async def test_a_suffixed_server_needs_no_claim(zims, monkeypatch):
    ctx = FakeCtx()
    ctx.decisions["kiwix"] = (False, tuple(names.bases(BARE)))
    names.bind(ctx)
    docker = Docker({f"{BARE}-{SFX}": _container(zims, labels={docker_names.HOUSE_LABEL: SFX})})
    monkeypatch.setattr(provision, "_run_docker", docker)
    await names.guard(f"{BARE}-{SFX}")
    assert docker.volume_calls() == []


@requires_db
async def test_reconcile_leaves_another_houses_server_alone_and_says_so(live_sdk, monkeypatch,
                                                                         tmp_path):
    zim_dir = tmp_path / "lib"
    zim_dir.mkdir()
    (zim_dir / "a.zim").write_bytes(b"zim")
    live_sdk.config = make_settings(zim_dir=str(zim_dir))
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    await server.ensure_row(live_sdk)
    await server.set_desired_state(live_sdk, "running")
    names.bind(_adopted_ctx())
    docker = Docker({BARE: _container(zim_dir)}, volumes=_theirs())
    monkeypatch.setattr(provision, "_run_docker", docker)
    assert await server.reconcile(live_sdk) == "refused"
    assert docker.acting() == []
    row = await server.read_row(live_sdk)
    assert row["status"] == "error"
    assert "belongs to another Domovoi house" in row["last_error"]
    assert OTHER not in row["last_error"]


async def test_recreate_is_refused_under_another_houses_claim(stub_sdk, zims, monkeypatch):
    from fastapi import HTTPException

    from domovoi_plugin_kiwix import core

    names.bind(_adopted_ctx())
    stub_sdk.config = make_settings(zim_dir=str(zims))
    docker = Docker({BARE: _container(zims)}, volumes=_theirs())
    monkeypatch.setattr(provision, "_run_docker", docker)
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    router = core._build_core_router(stub_sdk)
    endpoint = next(r.endpoint for r in router.routes if r.path == "/server/recreate")
    with pytest.raises(HTTPException) as e:
        await endpoint()
    assert e.value.status_code == 409 and "another Domovoi house" in e.value.detail
    assert docker.acting() == []


async def test_uninstall_leaves_another_houses_server_and_claim(stub_sdk, zims, monkeypatch):
    names.bind(_adopted_ctx())
    stub_sdk.config = make_settings(zim_dir=str(zims))
    docker = Docker({BARE: _container(zims)}, ps=f"{BARE}\n", volumes=_theirs())
    monkeypatch.setattr(provision, "_run_docker", docker)
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    with pytest.raises(uninstall.CleanupError, match="belongs to another Domovoi house"):
        await uninstall.run(stub_sdk, "purge")
    assert docker.acting() == [] and docker.volume_calls() == []
    assert CLAIM in docker.volumes


async def test_uninstall_removes_the_claim_last_and_only_when_ours(stub_sdk, zims, monkeypatch):
    names.bind(_adopted_ctx())
    stub_sdk.config = make_settings(zim_dir=str(zims))
    docker = Docker({BARE: _container(zims)}, ps=f"{BARE}\n",
                    volumes={CLAIM: {docker_names.HOUSE_LABEL: SFX}})
    monkeypatch.setattr(provision, "_run_docker", docker)
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    await uninstall.run(stub_sdk, "keep")
    assert docker.acting() == [("rm", "-f", BARE)]
    assert docker.calls[-1] == ("volume", "rm", "--", CLAIM)
    assert CLAIM not in docker.volumes


# ─── an older core: another house's labelled objects are never touched ─────

async def test_an_older_core_never_owns_a_labelled_object(zims, monkeypatch):
    names.bind(OldCoreCtx())
    labelled = {docker_names.HOUSE_LABEL: OTHER}
    assert names.owned(BARE, {}) is True
    assert names.owned(BARE, labelled) is False
    assert names.foreign(labelled) is True and names.foreign({}) is False
    docker = Docker({BARE: _container(zims, labels=labelled)})
    monkeypatch.setattr(provision, "_run_docker", docker)
    with pytest.raises(names.ClaimedElsewhere):
        await names.guard(BARE)


async def test_an_older_cores_uninstall_leaves_a_labelled_server(stub_sdk, zims, monkeypatch):
    names.bind(OldCoreCtx())
    stub_sdk.config = make_settings(zim_dir=str(zims))
    docker = Docker({BARE: _container(zims, labels={docker_names.HOUSE_LABEL: OTHER})},
                    ps=f"{BARE}\n")
    monkeypatch.setattr(provision, "_run_docker", docker)
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    with pytest.raises(uninstall.CleanupError, match="left running"):
        await uninstall.run(stub_sdk, "keep")
    assert docker.acting() == []


# ─── lows ───────────────────────────────────────────────────────────────────

async def test_labels_never_turn_doubt_into_none():
    class Unresolved(FakeCtx):
        def docker_labels(self):
            raise docker_names.IdentityUnknown("a copy question is open")

    names.bind(Unresolved())
    with pytest.raises(names.NotSettled):
        names.labels(f"{BARE}-{SFX}")
    assert names.labels(BARE) == {}          # a bare name never had any


@requires_db
async def test_an_old_server_holding_the_port_is_named_in_the_status(live_sdk, monkeypatch,
                                                                     tmp_path):
    """The old container wasn't recognised as this house's (a doubt), so this
    house's own server can't take the port: the admin is told why."""
    zim_dir = tmp_path / "lib"
    zim_dir.mkdir()
    (zim_dir / "a.zim").write_bytes(b"zim")
    live_sdk.config = make_settings(zim_dir=str(zim_dir))
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    await server.ensure_row(live_sdk)
    await server.set_desired_state(live_sdk, "running")
    ctx = FakeCtx()
    ctx.decisions["kiwix"] = (False, tuple(names.bases(BARE)))
    names.bind(ctx)
    docker = Docker({BARE: _container(zim_dir)})
    inner = docker.__call__

    async def port_busy(*args, timeout=60.0):
        if args[:1] == ("run",):
            docker.calls.append(args)
            return 125, "", "docker: Error response: Bind for 0.0.0.0:9467 failed: port is already allocated.\n"
        return await inner(*args, timeout=timeout)

    monkeypatch.setattr(provision, "_run_docker", port_busy)
    monkeypatch.setattr(provision, "image_present", lambda image: _true())
    assert await server.reconcile(live_sdk) == "error"
    msg = (await server.read_row(live_sdk))["last_error"]
    assert "port 9467" in msg and f"'{BARE}'" in msg
    assert f"docker rm -f {BARE}" in msg and "different HTTP port" in msg


async def _true() -> bool:
    return True


async def test_a_docker_that_does_not_answer_is_not_no_container(monkeypatch):
    async def mute(*args, timeout=60.0):
        return 1, "", "Cannot connect to the Docker daemon at unix:///var/run/docker.sock\n"

    monkeypatch.setattr(provision, "_run_docker", mute)
    with pytest.raises(provision.DockerUnanswered):
        await provision.container_state(BARE)

    async def absent(*args, timeout=60.0):
        return 1, "", f"Error: No such object: {BARE}\n"

    monkeypatch.setattr(provision, "_run_docker", absent)
    assert await provision.container_state(BARE) is None


def test_the_household_card_hides_the_suffix_and_the_core_s_text():
    from domovoi_plugin_kiwix.public import WAITING_PREFIX, public_server

    row = {"container_name": f"{BARE}-{SFX}", "status": "error",
           "last_error": f"{WAITING_PREFIX}: this house's identity isn't known yet (db: secret)"}
    card = public_server(row)
    assert card["container_name"] == BARE and card["last_error"] == WAITING_PREFIX
    full = public_server(row, admin=True)
    assert full["container_name"] == f"{BARE}-{SFX}" and "secret" in full["last_error"]
    # an adopted house's card is unchanged
    assert public_server({"container_name": BARE, "last_error": None})["container_name"] == BARE


@pytest.mark.parametrize("bad", ["", "a b", "-lead", "x" * 101, "a/b", "näme"])
async def test_a_container_name_docker_would_refuse_is_rejected_at_the_setting(bad, zims):
    from domovoi_plugin_kiwix.settings import KiwixSettings

    with pytest.raises(ValueError):                  # a save is refused
        KiwixSettings.model_validate({"container_name": bad})
    assert KiwixSettings.model_validate({"container_name": "domovoi-kiwix-kitchen"}).container_name
    names.bind(FakeCtx())
    assert not names.valid_setting(bad)
    with pytest.raises(names.NotSettled):          # never a ValueError out of reconcile
        names.container_name(bad)


@requires_db
async def test_a_failed_inspect_does_not_read_as_a_missing_server(live_sdk, monkeypatch, tmp_path):
    zim_dir = tmp_path / "lib"
    zim_dir.mkdir()
    (zim_dir / "a.zim").write_bytes(b"zim")
    live_sdk.config = make_settings(zim_dir=str(zim_dir))
    monkeypatch.setattr(provision, "docker_available", lambda: True)

    class Silent:
        async def total_books(self):
            return None

    monkeypatch.setattr(server, "local_client", lambda sdk: Silent())

    async def mute(*args, timeout=60.0):
        return 1, "", "Cannot connect to the Docker daemon\n"

    monkeypatch.setattr(provision, "_run_docker", mute)
    await server.ensure_row(live_sdk)
    await server.set_desired_state(live_sdk, "running")
    row = await server.probe_and_update(live_sdk)
    assert row["status"] == "unknown"


# ─── a claim belongs to its own set, whatever the setting says now ─────────

KITCHEN = "domovoi-kiwix-kitchen"


def _changed_setting(stub_sdk, zims, monkeypatch, docker):
    """The house adopted the bare server, then its Container name was changed;
    its row still holds the old bare name (the new server was never made)."""
    names.bind(_adopted_ctx())
    stub_sdk.config = make_settings(zim_dir=str(zims), container_name=KITCHEN)

    async def row(_sdk):
        return {"container_name": BARE, "managed": True, "zims_signature": "sig"}

    monkeypatch.setattr(server, "read_row", row)
    monkeypatch.setattr(provision, "_run_docker", docker)
    monkeypatch.setattr(provision, "docker_available", lambda: True)


@pytest.mark.parametrize("data", ["keep", "purge"])
async def test_a_changed_setting_does_not_open_the_old_set_to_uninstall(stub_sdk, zims, monkeypatch,
                                                                         data):
    docker = Docker({BARE: _container(zims), f"{BARE}-previous": _container(zims)},
                    ps=f"{BARE}\n{BARE}-previous\n", volumes=_theirs())
    _changed_setting(stub_sdk, zims, monkeypatch, docker)
    with pytest.raises(uninstall.CleanupError) as e:
        await uninstall.run(stub_sdk, data)
    assert "left running" in str(e.value) and f"'{BARE}'" in str(e.value)
    assert docker.acting() == []                       # nothing of the old server
    assert docker.volume_calls() == [] and docker.volumes[CLAIM][docker_names.HOUSE_LABEL] == OTHER


async def test_a_changed_setting_removes_the_old_set_and_its_own_claim_when_ours(
        stub_sdk, zims, monkeypatch):
    docker = Docker({BARE: _container(zims)}, ps=f"{BARE}\n",
                    volumes={CLAIM: {docker_names.HOUSE_LABEL: SFX},
                             f"{KITCHEN}-claim": {docker_names.HOUSE_LABEL: OTHER}})
    _changed_setting(stub_sdk, zims, monkeypatch, docker)
    await uninstall.run(stub_sdk, "keep")
    assert docker.acting() == [("rm", "-f", BARE)]
    assert CLAIM not in docker.volumes                  # the old set's claim, ours
    assert f"{KITCHEN}-claim" in docker.volumes         # never another's


async def test_the_claim_is_taken_from_the_objects_own_name():
    names.bind(_adopted_ctx())
    assert names.set_base(f"{BARE}-previous") == BARE
    assert names.set_base(BARE) == BARE
    assert names.set_base(f"{KITCHEN}-{SFX}-previous") == f"{KITCHEN}-{SFX}-previous"


async def test_uninstall_and_recreate_look_afresh_not_at_a_cached_yes(zims, monkeypatch):
    names.bind(_adopted_ctx())
    docker = Docker({BARE: _container(zims)}, volumes={CLAIM: {docker_names.HOUSE_LABEL: SFX}})
    monkeypatch.setattr(provision, "_run_docker", docker)
    looks = lambda: sum(1 for c in docker.calls if c[:2] == ("volume", "inspect"))  # noqa: E731
    await names.guard(BARE)
    await names.guard(BARE)
    assert looks() == 1                                 # the watchdog may keep the cache
    docker.volumes[CLAIM] = {docker_names.HOUSE_LABEL: OTHER}
    await names.guard(BARE)                             # still cached: a minute late at most
    with pytest.raises(names.ClaimedElsewhere):
        await names.guard(BARE, fresh=True)
    assert looks() == 2


async def test_uninstall_reads_labels_as_json(stub_sdk, zims, monkeypatch):
    """A label value with a comma in it (the home folder) can't confuse the read."""
    names.bind(FakeCtx())
    stub_sdk.config = make_settings(zim_dir=str(zims))
    mine = f"{BARE}-{SFX}"
    docker = Docker({mine: _container(zims, labels={docker_names.HOUSE_LABEL: SFX,
                                                     "org.domovoi.home-dir": "/home/a,b/.domovoi"})},
                    ps=f"{mine}\n")
    monkeypatch.setattr(provision, "_run_docker", docker)
    monkeypatch.setattr(provision, "docker_available", lambda: True)
    await uninstall.run(stub_sdk, "keep")
    assert docker.acting() == [("rm", "-f", mine)]
    assert not any("{{.Labels}}" in a for c in docker.calls for a in c)


async def test_the_guard_expects_nothing_in_the_refused_state(stub_sdk, monkeypatch):
    from domovoi_plugin_kiwix import guard

    names.bind(FakeCtx())
    names._CTX.decisions["kiwix"] = (True, tuple(names.bases(BARE)))
    monkeypatch.setattr(server, "_REFUSED", names.refusal(BARE))
    exp = await guard.expectation(stub_sdk)
    assert exp.name != BARE and "another Domovoi house" in (exp.reason or "")


async def test_a_name_stored_too_long_still_loads_and_waits_in_plain_words(zims):
    from domovoi_plugin_kiwix.settings import KiwixSettings

    long = "x" * 150
    cfg = KiwixSettings(container_name=long)             # loading never fails
    assert cfg.container_name == long
    names.bind(FakeCtx())
    with pytest.raises(names.NotSettled, match="Container name setting"):
        await names.ensure(_Sdk(zims, container_name=long), None)
    with pytest.raises(ValueError):                      # but a save of it is refused
        KiwixSettings.model_validate({"container_name": long})
    assert KiwixSettings.model_validate({"container_name": "good-name"}).container_name == "good-name"


async def test_a_changed_setting_recreate_touches_nothing_of_the_old_set(stub_sdk, zims, monkeypatch):
    from domovoi_plugin_kiwix import core

    docker = Docker({BARE: _container(zims)}, volumes=_theirs())
    _changed_setting(stub_sdk, zims, monkeypatch, docker)

    async def noop(*a, **k):
        return None

    monkeypatch.setattr(server, "_update_row", noop)
    monkeypatch.setattr(server, "set_desired_state", noop)
    monkeypatch.setattr(server, "refresh_soon", lambda *a, **k: None)
    endpoint = next(r.endpoint for r in core._build_core_router(stub_sdk).routes
                    if r.path == "/server/recreate")
    await endpoint()
    assert docker.acting() == [("rm", "-f", f"{KITCHEN}-{SFX}")]


# ─── a decision the core declines leaves no claim of this house's behind ───

class DecliningCtx(FakeCtx):
    """The core has proved this house a copy: adopt_legacy(…, True) is
    recorded as declined and returns False."""

    async def adopt_legacy(self, bases, ours, *, group=None) -> bool:
        return await super().adopt_legacy(bases, False, group=group)


async def test_a_claim_made_for_an_adoption_the_core_declines_is_removed(zims, monkeypatch):
    ctx = DecliningCtx()
    names.bind(ctx)
    docker = Docker({BARE: _container(zims)})
    monkeypatch.setattr(provision, "_run_docker", docker)
    assert await names.ensure(_Sdk(zims), _row(zims)) == f"{BARE}-{SFX}"
    assert ctx.legacy_decision("kiwix") is False
    assert not any(v.get(docker_names.HOUSE_LABEL) == SFX for v in docker.volumes.values())
    assert ("volume", "rm", "--", CLAIM) in docker.calls


async def test_the_undo_never_touches_another_houses_claim(zims, monkeypatch):
    ctx = DecliningCtx()
    names.bind(ctx)
    docker = Docker({BARE: _container(zims)}, volumes=_theirs())
    monkeypatch.setattr(provision, "_run_docker", docker)
    await names.ensure(_Sdk(zims), _row(zims))
    assert docker.volumes[CLAIM][docker_names.HOUSE_LABEL] == OTHER
    assert docker.volume_calls() == []


async def test_a_later_pass_cleans_a_claim_left_on_a_declined_set(zims, monkeypatch):
    ctx = FakeCtx()
    ctx.decisions["kiwix"] = (False, tuple(names.bases(BARE)))
    names.bind(ctx)
    docker = Docker({}, volumes={CLAIM: {docker_names.HOUSE_LABEL: SFX}})
    monkeypatch.setattr(provision, "_run_docker", docker)
    assert await names.ensure(_Sdk(zims), None) == f"{BARE}-{SFX}"
    assert CLAIM not in docker.volumes
    await names.ensure(_Sdk(zims), None)                 # once per process: no second look
    assert sum(1 for c in docker.calls if c[:2] == ("volume", "inspect")) == 1


async def test_docker_silent_during_the_undo_is_not_settled(zims, monkeypatch):
    ctx = FakeCtx()
    ctx.decisions["kiwix"] = (False, tuple(names.bases(BARE)))
    names.bind(ctx)

    async def mute(*args, timeout=60.0):
        return 1, "", "Cannot connect to the Docker daemon\n"

    monkeypatch.setattr(provision, "_run_docker", mute)
    with pytest.raises(names.NotSettled):
        await names.ensure(_Sdk(zims), None)
    docker = Docker({}, volumes={CLAIM: {docker_names.HOUSE_LABEL: SFX}})
    monkeypatch.setattr(provision, "_run_docker", docker)
    await names.ensure(_Sdk(zims), None)                 # retried: the claim goes
    assert CLAIM not in docker.volumes


async def test_a_core_that_will_decline_gets_no_claim_at_all(zims, monkeypatch):
    class Copy(DecliningCtx):
        def legacy_adoptable(self) -> bool:
            return False

    ctx = Copy()
    names.bind(ctx)
    docker = Docker({BARE: _container(zims)})
    monkeypatch.setattr(provision, "_run_docker", docker)
    assert await names.ensure(_Sdk(zims), _row(zims)) == f"{BARE}-{SFX}"
    assert not any(c[:2] == ("volume", "create") for c in docker.calls)
    assert ctx.adopt_calls == [((BARE, f"{BARE}-previous"), False, "kiwix")]


async def test_a_core_without_legacy_adoptable_behaves_as_before(zims, monkeypatch):
    ctx = FakeCtx()
    assert not hasattr(ctx, "legacy_adoptable")
    names.bind(ctx)
    docker = Docker({BARE: _container(zims)})
    monkeypatch.setattr(provision, "_run_docker", docker)
    assert await names.ensure(_Sdk(zims), _row(zims)) == BARE
    assert CLAIM in docker.volumes
