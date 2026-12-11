"""Test harness for the kiwix plugin.

Same tiers as the sibling plugins: USE_STUBS forced before any domovoi
import, DATABASE_URL pinned to the ``_test`` sibling (with the refuse
guard), plugin migrations applied via the core runner, ``stub_sdk``
(no DB) + ``live_sdk`` (test DB, recording realtime/speech doubles).
"""

from __future__ import annotations

# First, before anything imports the rest of domovoi: HOME/USERPROFILE become a
# temp folder, so loading the plugin through core's loader never writes the
# real ~/.domovoi (logs/plugin_<slug>.log). The guard fails the run, naming
# the paths, if the real home changed anyway. Same module core's own root
# conftest uses (domovoi/tests/home_isolation.py).
from domovoi.tests import home_isolation  # noqa: E402  (stdlib only)

home_isolation.isolate()
home_isolation.start_guard()

import asyncio
import os
import socket
import sys
from pathlib import Path
from types import SimpleNamespace

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT))

os.environ.setdefault("USE_STUBS", "true")

_DEFAULT_DB = "postgresql+asyncpg://domovoi:domovoi@localhost:6432/domovoi"


def _resolve_test_database_url() -> str:
    explicit = os.environ.get("TEST_DATABASE_URL")
    if explicit:
        return explicit
    prod = os.environ.get("DATABASE_URL") or _DEFAULT_DB
    head, sep, dbname = prod.rpartition("/")
    dbname_only, _, query = dbname.partition("?")
    if dbname_only.endswith("_test"):
        return prod
    return f"{head}{sep}{dbname_only}_test" + (f"?{query}" if query else "")


def _refuse_live_database(url: str) -> None:
    """Never a database by accident: with no TEST_DATABASE_URL or
    DATABASE_URL set the run stops (the old built-in default was port 6432,
    where an installed Domovoi keeps its live Postgres), and port 6432 needs
    DOMOVOI_TEST_DB_ON_6432=1 (a development compose Postgres). The same
    rule as the core's domovoi/tests/db_guard.py, kept here so the tests
    also guard on cores without it."""
    from urllib.parse import urlsplit

    if not (os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")):
        raise RuntimeError(
            "Refusing to pick a test database: set TEST_DATABASE_URL (or DATABASE_URL) "
            "to a migrated *_test database, e.g. on the test Postgres at 127.0.0.1:6433.")
    try:
        port = urlsplit(url).port or 5432
    except ValueError:
        port = None
    if port == 6432 and os.environ.get("DOMOVOI_TEST_DB_ON_6432") != "1":
        raise RuntimeError(
            "Refusing a test database on port 6432 (an installed Domovoi's live Postgres). "
            "If 6432 here is your development compose Postgres, set DOMOVOI_TEST_DB_ON_6432=1.")

_url = _resolve_test_database_url()
_refuse_live_database(_url)
os.environ["DATABASE_URL"] = _url
_dbname = os.environ["DATABASE_URL"].rsplit("/", 1)[-1].partition("?")[0]
if not _dbname.endswith("_test"):
    raise RuntimeError(
        f"Refusing to run tests against database {_dbname!r} — set "
        f"TEST_DATABASE_URL to a database whose name ends with '_test'."
    )

import pytest
import pytest_asyncio
from sqlalchemy import text

from domovoi.config import settings
from domovoi.db.session import engine
from domovoi.plugins_runtime.migrations import PluginMigrationRunner
from domovoi.sdk.testing import make_stub_sdk

from domovoi_plugin_kiwix.settings import KiwixSettings

_TABLES = (
    "plugin_kiwix.kiwix_server",
    "plugin_kiwix.kiwix_zims",
    "plugin_kiwix.kiwix_lookups",
    "plugin_kiwix.kiwix_downloads",
)


def _db_reachable() -> bool:
    url = settings.database_url
    try:
        tail = url.split("@", 1)[1]
        host_port = tail.split("/", 1)[0]
        host, _, port_s = host_port.rpartition(":")
        with socket.create_connection((host, int(port_s)), timeout=1.0):
            return True
    except (OSError, ValueError, IndexError):
        return False


_DB_OK = _db_reachable()

requires_db = pytest.mark.skipif(
    not _DB_OK,
    reason="Postgres not reachable at DATABASE_URL — start the dev container.",
)


if _DB_OK:
    asyncio.run(
        PluginMigrationRunner("kiwix", PLUGIN_ROOT / "migrations").apply_all()
    )


class FakeRealtime:
    def __init__(self) -> None:
        self.notified: list[tuple[str, str]] = []

    async def notify(self, session, suffix, reason=""):
        self.notified.append((suffix, reason))
        return f"plugin_kiwix_{suffix}"


def make_settings(**overrides) -> KiwixSettings:
    base = KiwixSettings.model_construct().model_dump()
    base.update(overrides)
    return KiwixSettings.model_construct(**base)


@pytest.fixture
def stub_sdk(tmp_path):
    sdk = make_stub_sdk("kiwix", data_dir=tmp_path / "data")
    sdk.config = make_settings(zim_dir=str(tmp_path / "zims"))
    sdk.realtime = FakeRealtime()
    sdk.core_config = SimpleNamespace(use_stubs=True)
    return sdk


@pytest_asyncio.fixture
async def live_sdk(tmp_path):
    """Real PluginSDK on the test DB; realtime + speech are recorders
    (sdk.speech is a real SpeechAPI but unbound here — tests that need
    assertions swap in the stub tier's RecordingSpeech)."""
    from domovoi.sdk.facade import build_sdk
    from domovoi.sdk.testing import RecordingSpeech

    async with engine.begin() as conn:
        for table in _TABLES:
            await conn.execute(text(f"TRUNCATE {table}"))

    sdk = build_sdk("kiwix", version="1.0.0", data_dir=tmp_path / "data")
    sdk.config = make_settings(zim_dir=str(tmp_path / "zims"))
    sdk.realtime = FakeRealtime()
    sdk.speech = RecordingSpeech()
    yield sdk
    sdk.teardown()

@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session):
    home_isolation.check_guard(session)


def pytest_terminal_summary(terminalreporter):
    home_isolation.write_report(terminalreporter)


def pytest_unconfigure(config):
    home_isolation.cleanup()


@pytest.fixture(autouse=True)
def _names_unbound():
    """names.py keeps the context register() was given; a test that loads the
    plugin through the core must not leave it for the next test."""
    from domovoi_plugin_kiwix import names

    yield
    names.bind(None)
