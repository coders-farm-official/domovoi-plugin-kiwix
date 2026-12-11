"""A7-01 — which credential each kiwix route takes, on both hops.

The dashboard lookup and the status probe used to be ``@open_endpoint``
on the core: anyone on the LAN could run lookups (each one recorded in
the Library feed with its question) and make the core run the docker CLI
on demand. Their dashboard proxies carried no marker, so the web gate put
them on the ADMIN tier and a paired phone was refused. Both hops are now
``@device_endpoint``: the household token or an admin Bearer, nothing
else; the web proxy forwards the caller's credential to the core route,
which checks it again.

DB-free: the routers are mounted behind the real gate
(``domovoi.webkit.enforce_route_tier``) with ``domovoi.admin_auth``'s
database primitives replaced by an in-memory household (admin set up,
one valid token), the same seam the core's auth tests use.
"""

from __future__ import annotations

from contextlib import asynccontextmanager

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from domovoi import admin_auth, webkit

from domovoi_plugin_kiwix import core as core_mod
from domovoi_plugin_kiwix import web as web_mod

TOKEN = "household-token-for-the-tier-tests"

# Every non-GET route, and every gated GET, with the tier it must carry.
CORE_TIERS = {
    ("POST", "/probe"): "device",
    ("POST", "/remote-catalog/refresh"): "device",
    ("POST", "/lookup"): "device",
    ("POST", "/history/{lookup_id}/wrong"): "device",
    ("POST", "/history/{lookup_id}/dry-run"): "device",
    ("POST", "/history/clear"): "admin",
    ("POST", "/server/start"): "admin",
    ("POST", "/server/stop"): "admin",
    ("POST", "/server/recreate"): "admin",
    ("POST", "/downloads"): "admin",
    ("POST", "/downloads/{download_id}/cancel"): "admin",
    ("POST", "/downloads/{download_id}/retry"): "admin",
}
WEB_TIERS = {
    ("POST", "/lookup"): "device",
    ("POST", "/catalog-refresh"): "device",
    ("POST", "/probe"): "device",
    ("POST", "/history/{lookup_id}/wrong"): "device",
    ("POST", "/history/{lookup_id}/dry-run"): "device",
    ("POST", "/history/clear"): "admin",
    ("POST", "/server/start"): "admin",
    ("POST", "/server/stop"): "admin",
    ("POST", "/server/recreate"): "admin",
    ("POST", "/downloads"): "admin",
    ("POST", "/downloads/{download_id}/cancel"): "admin",
    ("POST", "/downloads/{download_id}/retry"): "admin",
}

BODIES = {
    "/lookup": {"query": "sourdough"},
    "/probe": None,
}


def _tiers(router) -> dict[tuple[str, str], str]:
    out = {}
    for route in router.routes:
        tier = webkit.endpoint_tier(getattr(route, "endpoint", None))
        for method in getattr(route, "methods", None) or ():
            if method in ("GET", "HEAD") and tier != "device":
                continue          # open reads, not what this table is about
            if method == "HEAD":
                continue
            out[(method, route.path)] = tier
    return out


@pytest.fixture
def household(monkeypatch):
    """Admin set up (so no pre-setup grace), one valid household token."""
    admin_auth.DEVICE_TOKEN_BACKOFF.reset()

    @asynccontextmanager
    async def scope():
        yield object()

    async def has_admin_auth(_s):
        return True

    async def validate_token(_s, token):
        return False

    async def validate_device_token(_s, candidate):
        return candidate == TOKEN

    monkeypatch.setattr(admin_auth, "session_scope", scope)
    monkeypatch.setattr(admin_auth, "has_admin_auth", has_admin_auth)
    monkeypatch.setattr(admin_auth, "validate_token", validate_token)
    monkeypatch.setattr(admin_auth, "validate_device_token", validate_device_token)
    yield
    admin_auth.DEVICE_TOKEN_BACKOFF.reset()


@pytest.fixture
def quiet_core(monkeypatch):
    """The two household actions' bodies, with nothing behind them: a
    lookup that finds nothing and a probe with no row."""
    calls: list[str] = []

    async def perform(sdk, query, *, room_id, origin, **kw):
        calls.append(f"lookup:{origin}")
        return "the offline library does not seem to cover that"

    async def check_now(sdk):
        calls.append("probe")
        return None

    monkeypatch.setattr(core_mod.answers, "perform", perform)
    monkeypatch.setattr(core_mod.server, "check_now", check_now)
    return calls


def _gated(router, prefix: str) -> TestClient:
    app = FastAPI()
    app.include_router(
        router, prefix=prefix, dependencies=[Depends(webkit.enforce_route_tier)]
    )
    return TestClient(app, raise_server_exceptions=False)


class _ForwardingCore:
    """Records the credential each proxied call carried to the core."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str | None]] = []

    async def get(self, path, *, params=None):
        return {"docker_available": True}

    async def post(self, path, *, json=None):
        self.calls.append((path, None))
        return {"ok": True}

    async def post_admin(self, path, *, json=None, request=None, forward_auth=True):
        token = request.headers.get("x-device-token") if request is not None else None
        self.calls.append((path, token))
        return {"ok": True}


class _Ctx:
    def __init__(self) -> None:
        self.slug = "kiwix"
        self.core = _ForwardingCore()
        self.routers: list = []

    @asynccontextmanager
    async def db_session_scope(self):  # pragma: no cover — not reached
        raise AssertionError("no DB in the tier tests")
        yield

    def add_router(self, router) -> None:
        self.routers.append(router)


def _web():
    ctx = _Ctx()
    web_mod.register_web(ctx)
    return ctx, ctx.routers[0]


# ─── the tables ──────────────────────────────────────────────────────────


def test_core_routes_carry_the_household_tier(stub_sdk) -> None:
    assert _tiers(core_mod._build_core_router(stub_sdk)) == CORE_TIERS


def test_web_routes_carry_the_household_tier() -> None:
    _, router = _web()
    mutations = {k: v for k, v in _tiers(router).items() if k[0] != "GET"}
    assert mutations == WEB_TIERS


def test_no_mutation_is_open_to_a_caller_with_no_credential(stub_sdk) -> None:
    _, router = _web()
    for table in (_tiers(core_mod._build_core_router(stub_sdk)), _tiers(router)):
        assert "open" not in table.values()


# ─── the gate, both hops ─────────────────────────────────────────────────


@pytest.mark.parametrize("path", sorted(BODIES))
def test_the_core_refuses_an_anonymous_caller(
    household, quiet_core, stub_sdk, path
) -> None:
    client = _gated(core_mod._build_core_router(stub_sdk), "/v1/plugins/kiwix")
    resp = client.post(f"/v1/plugins/kiwix{path}", json=BODIES[path])
    assert resp.status_code == 401, resp.text
    assert quiet_core == [], "nothing ran for an anonymous caller"


@pytest.mark.parametrize("path", sorted(BODIES))
def test_the_core_lets_the_household_token_through(
    household, quiet_core, stub_sdk, path
) -> None:
    client = _gated(core_mod._build_core_router(stub_sdk), "/v1/plugins/kiwix")
    resp = client.post(
        f"/v1/plugins/kiwix{path}", json=BODIES[path],
        headers={admin_auth.DEVICE_TOKEN_HEADER: TOKEN},
    )
    assert resp.status_code == 200, resp.text
    assert len(quiet_core) == 1


@pytest.mark.parametrize("path", sorted(BODIES))
def test_the_dashboard_hop_takes_the_household_token_and_forwards_it(
    household, path
) -> None:
    ctx, router = _web()
    client = _gated(router, "/api/plugins/kiwix")
    anonymous = client.post(f"/api/plugins/kiwix{path}", json=BODIES[path])
    assert anonymous.status_code == 401
    assert ctx.core.calls == []

    resp = client.post(
        f"/api/plugins/kiwix{path}", json=BODIES[path],
        headers={admin_auth.DEVICE_TOKEN_HEADER: TOKEN},
    )
    assert resp.status_code == 200, resp.text
    assert ctx.core.calls == [(path.lstrip("/"), TOKEN)]
