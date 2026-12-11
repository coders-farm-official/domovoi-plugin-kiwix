"""The plugin against an OLDER core: it must install, load and answer on
Domovoi 1.4.0 (plugin SDK 1.11), History included.

The case runs this plugin's own manifest, loader, handler, route-tier,
lookup-source and History tests in a subprocess whose import path puts
core v1.4.0 first, so what the old loader accepts and the old SDK
provides is what is tested (the History tests use the same test database
and the v1.4.0 migration runner). The core comes from git:
``DOMOVOI_CORE_REPO`` (a Domovoi checkout; default the sibling
``../domovoi``) supplies the v1.4.0 tag. The pattern is the weather
plugin's (``domovoi-plugin-weather/tests/test_core_compat.py``).
"""

from __future__ import annotations

import os
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path

import pytest

from tests.conftest import PLUGIN_ROOT

CORE_REPO = Path(os.environ.get("DOMOVOI_CORE_REPO", PLUGIN_ROOT.parent / "domovoi"))
SUITE = ["tests/test_manifest.py", "tests/test_plugin_load.py", "tests/test_handler.py",
         "tests/test_route_tiers.py", "tests/test_lookup_source.py", "tests/test_history.py",
         # 1.4.4's uninstall hook is additive: register() needs no on_uninstall.
         "tests/test_uninstall.py::test_register_needs_no_hook_on_an_older_core"]

PROBE = r"""
import sys
from pathlib import Path
import domovoi.sdk as sdk
from domovoi.plugins_runtime.manifest import parse_manifest_dir
m = parse_manifest_dir(Path(sys.argv[1]))
print("SDK", sdk.API_VERSION, "VERSION", m.version,
      "WORKERS", ",".join(sorted(w.name for w in m.workers)))
"""


_SITECUSTOMIZE = (
    "import sys\n"
    "sys.meta_path[:] = [f for f in sys.meta_path\n"
    "                    if 'editable' not in type(f).__name__.lower()\n"
    "                    and 'editable' not in getattr(f, '__name__', '').lower()\n"
    "                    and '__editable__' not in getattr(f, '__module__', '')]\n"
)
_NO_EDITABLE: list[Path] = []


def _no_editable_dir() -> Path:
    """A folder whose ``sitecustomize`` drops an editable install's import
    finder: in a development venv (``pip install -e`` of a Domovoi
    checkout) that finder serves any ``domovoi.*`` module the archived
    core lacks from the checkout instead, so an old core would quietly
    gain newer modules (a real v1.4.0 house has no ``domovoi.home_location``)."""
    if not _NO_EDITABLE:
        import tempfile

        d = Path(tempfile.mkdtemp(prefix="no-editable-"))
        (d / "sitecustomize.py").write_text(_SITECUSTOMIZE, encoding="utf-8")
        _NO_EDITABLE.append(d)
    return _NO_EDITABLE[0]


def _run(core: Path, args: list[str], home: Path) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(_no_editable_dir()), str(core)]), "PYTHONUTF8": "1",
           "DOMOVOI_TEST_HOME_GUARD": "off", "HOME": str(home), "USERPROFILE": str(home)}
    return subprocess.run([sys.executable, *args], cwd=PLUGIN_ROOT, env=env,
                          capture_output=True, text=True, timeout=600)


@pytest.fixture(scope="module")
def core_140(tmp_path_factory) -> Path:
    if not (CORE_REPO / ".git").exists():
        pytest.skip("no Domovoi checkout to take v1.4.0 from (DOMOVOI_CORE_REPO)")
    tag = subprocess.run(["git", "-C", str(CORE_REPO), "rev-parse", "--verify", "-q", "v1.4.0^{commit}"],
                         capture_output=True, text=True)
    if tag.returncode != 0:
        pytest.skip("tag v1.4.0 not in the Domovoi checkout")
    dest = tmp_path_factory.mktemp("core140")
    tar = dest / "core.tar"
    subprocess.run(["git", "-C", str(CORE_REPO), "archive", "-o", str(tar), "v1.4.0", "domovoi"], check=True)
    with tarfile.open(tar) as t:
        t.extractall(dest, filter="data")
    return dest


def test_installs_loads_and_records_history_on_core_1_4_0(core_140, tmp_path) -> None:
    probe = _run(core_140, ["-c", PROBE, str(PLUGIN_ROOT)], tmp_path)
    assert probe.returncode == 0, probe.stderr[-2000:]
    assert "SDK 1.11.0" in probe.stdout          # really the old core, not the venv's
    version = tomllib.loads((PLUGIN_ROOT / "domovoi-plugin.toml").read_text("utf-8"))["plugin"]["version"]
    assert f"VERSION {version}" in probe.stdout
    assert "kiwix_history_cleanup" in probe.stdout
    r = _run(core_140, ["-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(PLUGIN_ROOT),
                        *SUITE], tmp_path)
    assert r.returncode == 0, (r.stdout + r.stderr)[-4000:]
    # Nothing skipped: a History test that skips (no test database) would
    # hide exactly what this is here to check.
    summary = [line for line in r.stdout.splitlines() if " passed" in line][-1]
    assert "skipped" not in summary, r.stdout[-800:]


# ─── core main and next/1.5.0: the houses on the main channel ────────────
#
# Two houses follow main, and next/1.5.0 (SDK 1.17: the voice-history
# event and setting; 1.18 today) is what main becomes. The same suite runs
# there, and the forget hook is driven through the core's REAL event bus.

MAIN_REF = os.environ.get("DOMOVOI_CORE_MAIN_REF", "origin/main")
NEXT_REF = os.environ.get("DOMOVOI_CORE_NEXT_REF", "origin/next/1.5.0")

FORGET_PROBE = r"""
import asyncio
from types import SimpleNamespace
import domovoi.sdk as sdkmod
from domovoi.events import EVENTS
from domovoi.sdk.coreconfig import CoreConfigView
from domovoi.sdk.facade import build_sdk
from domovoi_plugin_kiwix import history
from tests.conftest import make_settings

async def main():
    sdk = build_sdk("kiwix", version="0", data_dir=None)
    sdk.config = make_settings(lookup_retention_days=0)
    forgot = []

    async def fake_forget(_sdk, pid):
        forgot.append(pid)
        return 0

    history.forget = fake_forget
    subscribed = history.follow_forget(sdk)
    print("SDK", sdkmod.API_VERSION, "SUBSCRIBED", subscribed)
    if subscribed:
        EVENTS.emit("core.voice_history_deleted", {"person_id": 7})
        EVENTS.emit("core.voice_history_deleted", {"person_id": None})
        for _ in range(50):
            if len(forgot) == 2:
                break
            await asyncio.sleep(0.02)
    print("FORGOT", forgot)
    keep = getattr(CoreConfigView(), "voice_history_keep", None)
    print("KEEP", keep, "DAYS", history.retention_days(sdk))
    sdk.teardown()

asyncio.run(main())
"""


def _core_at(ref: str, tmp_path_factory) -> Path:
    if not (CORE_REPO / ".git").exists():
        pytest.skip(f"no Domovoi checkout to take {ref} from (DOMOVOI_CORE_REPO)")
    found = subprocess.run(["git", "-C", str(CORE_REPO), "rev-parse", "--verify", "-q",
                            f"{ref}^{{commit}}"], capture_output=True, text=True)
    if found.returncode != 0:
        pytest.skip(f"{ref} not in the Domovoi checkout")
    dest = tmp_path_factory.mktemp("core")
    tar = dest / "core.tar"
    subprocess.run(["git", "-C", str(CORE_REPO), "archive", "-o", str(tar), ref,
                    "domovoi", "requirements.lock"], check=True)
    with tarfile.open(tar) as t:
        t.extractall(dest, filter="data")
    return dest


@pytest.mark.parametrize("ref", [MAIN_REF, NEXT_REF])
def test_installs_loads_and_records_history_on_main_and_next(ref, tmp_path_factory,
                                                             tmp_path) -> None:
    core = _core_at(ref, tmp_path_factory)
    probe = _run(core, ["-c", PROBE, str(PLUGIN_ROOT)], tmp_path)
    assert probe.returncode == 0, probe.stderr[-2000:]
    r = _run(core, ["-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", str(PLUGIN_ROOT),
                    *SUITE, "tests/test_security_2026_11_23.py"], tmp_path)
    assert r.returncode == 0, (r.stdout + r.stderr)[-4000:]
    summary = [line for line in r.stdout.splitlines() if " passed" in line][-1]
    assert "skipped" not in summary, r.stdout[-800:]


def test_the_real_forget_event_reaches_the_history_on_next(tmp_path_factory, tmp_path) -> None:
    """next/1.5.0's own bus delivers core.voice_history_deleted to the
    plugin (a person, then everyone), and its voice_history_keep caps
    History (0 = the plugin's "keep" yields to the house's 90 days)."""
    core = _core_at(NEXT_REF, tmp_path_factory)
    r = _run(core, ["-c", FORGET_PROBE], tmp_path)
    assert r.returncode == 0, (r.stdout + r.stderr)[-3000:]
    out = r.stdout
    if "SUBSCRIBED False" in out:
        pytest.fail(f"{NEXT_REF} has no core.voice_history_deleted (SDK 1.17+): {out}")
    assert "FORGOT [7, None]" in out, out
    assert "KEEP 90 DAYS 90" in out, out


def test_an_old_core_without_the_event_is_left_alone(core_140, tmp_path) -> None:
    r = _run(core_140, ["-c", FORGET_PROBE], tmp_path)
    assert r.returncode == 0, (r.stdout + r.stderr)[-3000:]
    assert "SUBSCRIBED False" in r.stdout and "KEEP None DAYS 0" in r.stdout, r.stdout
