"""M2 task 12: no member can read or change another member's data, and every authenticated route is classified.

Each test signs up two members, A and B, seeds A's data directly in Mongo with a unique marker, and calls
the route as B. A read must not show the marker to B (and must show it to A, so the check is not vacuous).
A write by B must leave every document A owns unchanged.
"""

import os
import uuid

os.environ.setdefault("DEBUG", "True")
os.environ.setdefault("JWT_SECRET", "test-secret-for-cross-user-isolation-more-than-32-chars")
os.environ.setdefault("CORS_ORIGINS", "http://localhost:3000")
os.environ.setdefault("MARKET_DATA_SOURCE", "simulated")
os.environ.setdefault("TRADING_MODE", "paper")
os.environ.setdefault("RUNTIME_ROLE", "api")
os.environ.setdefault("API_EMBED_BOT_MANAGER", "false")
os.environ.setdefault("RUN_MONGO_INDEX_BOOTSTRAP", "false")

import random
from contextlib import asynccontextmanager
from typing import Any, NamedTuple

import httpx
import pytest
from auth_helpers import signup_member
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.routing import APIRoute, iter_route_contexts

import api_routes_v3
from api_exchange_key_routes_v2 import get_exchange_credential_service
from app_factory import create_app
from app_state import db
from auth_core import get_current_user
from services.authorization_v2 import Scope
from services.credential_vault_v2 import CredentialSealer
from services.exchange_credential_service_v2 import ExchangeCredentialServiceV2
from services.exchange_key_permissions_v2 import KeyPermissions
from services.scope_enforcement_middleware_v2 import OPERATOR_KEY_ADMIN_ONLY_MESSAGE, is_operator_key_path

PASSWORD = "CrossUserIsolation123!"
ADMIN_GUARD_MESSAGE = "Admin privileges required"
FAR_FUTURE = "9999-12-31T00:00:00+00:00"  # sorts first in every "latest" query, so the seeded document is the one read
SEEDED_HOSTNAME = "cross-user-isolation-test"

# Fields whose value the route computes with, so the marker must be a number. x.25 is exact in binary floating point.
NUMERIC_MARKER_FIELDS = {"total_equity", "daily_pnl", "realized_pnl"}
# GET /api/ops/audit-chain/verify reports only a status and counts. A's seeded record breaks the chain,
# so "tamper_detected" in a response proves A's chain was read.
EVIDENCE_TEXT = {"live_order_audits": "tamper_detected"}
# One document per user (unique index on user_id): seeded with an upsert instead of an insert.
SINGLETON_COLLECTIONS = {"bot_configs", "portfolio_state"}
# Every collection that holds a member's documents under user_id. The write test compares all of them.
USER_COLLECTIONS = [
    "alerts",
    "bot_configs",
    "exchange_credentials",
    "ledger_entries",
    "live_halts",
    "live_order_audits",
    "portfolio_state",
    "positions_v2",
    "reconciliation_reports",
    "refresh_tokens",
    "risk_metrics",
    "risk_settings_history",
    "trades_v2",
]


# ---------------------------------------------------------------------------------------------- fixtures


@pytest.fixture(scope="module")
def sealer():
    private = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    pem = private.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    return CredentialSealer(pem)


class ViewTradeChecker:
    """Stands in for the exchange: no permission check leaves the test process."""

    async def check(self, api_key: str, api_secret: str) -> KeyPermissions:
        return KeyPermissions(can_view=True, can_trade=True, can_withdraw=False, raw=["view", "trade"])


class Member(NamedTuple):
    id: str
    email: str
    headers: dict[str, str]


@asynccontextmanager
async def app_client(sealer):
    app = create_app()
    checker = ViewTradeChecker()
    service = ExchangeCredentialServiceV2(db, sealer, {"coinbase_advanced": checker, "kraken": checker})
    app.dependency_overrides[get_exchange_credential_service] = lambda: service
    ip = f"10.{random.randint(0, 255)}.{random.randint(0, 255)}.{random.randint(1, 254)}"
    transport = httpx.ASGITransport(app=app, client=(ip, 40000))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


async def new_member(client: httpx.AsyncClient, tag: str) -> Member:
    email = f"isolation-{tag}-{uuid.uuid4().hex}@example.com"
    body = await signup_member(client, email, PASSWORD)
    return Member(body["user"]["id"], email, {"Authorization": f"Bearer {body['access_token']}"})


@asynccontextmanager
async def two_members(sealer):
    members: list[Member] = []
    try:
        async with app_client(sealer) as client:
            members.append(await new_member(client, "a"))
            members.append(await new_member(client, "b"))
            yield client, members[0], members[1]
    finally:
        await cleanup(members)


async def cleanup(members: list[Member]) -> None:
    for member in members:
        for name in USER_COLLECTIONS:
            await db[name].delete_many({"user_id": member.id})
        await db.live_halts.delete_many({"created_by": member.id})
        await db.users.delete_many({"id": member.id})
        await db.auth_failures.delete_many({"email": member.email})
    await db.worker_heartbeats.delete_many({"hostname": SEEDED_HOSTNAME})


def new_marker(field: str) -> Any:
    if field in NUMERIC_MARKER_FIELDS:
        return random.randint(1_000_000, 9_999_999) + 0.25
    return f"marker-{uuid.uuid4().hex}"


def marker_text(marker: Any) -> str:
    return repr(marker) if isinstance(marker, float) else str(marker)


def base_document(collection: str, user_id: str) -> dict[str, Any]:
    """A minimal, valid document of each seeded collection, owned by user_id."""
    unique = uuid.uuid4().hex
    documents = {
        "alerts": {"id": unique, "type": "isolation_test", "severity": "info", "message": "seeded", "context": {}, "created_at": FAR_FUTURE},
        "bot_configs": {"is_active": False, "halt_reason": "seeded"},
        "exchange_credentials": {
            "id": unique,
            "exchange": "kraken",
            "label": "seeded",
            "key_last4": "abcd",
            "sealed": {"wrapped_key": "seeded"},
            "permissions": {"can_view": True, "can_trade": True, "can_withdraw": False},
            "status": "active",
            "checked_at": FAR_FUTURE,
            "created_at": FAR_FUTURE,
        },
        "ledger_entries": {"entry_id": unique, "event_type": "BUY_FILL", "symbol": "SEEDED", "cash_delta": -100.0, "base_delta": 1.0, "cost_basis_delta": 100.0, "created_at": FAR_FUTURE},
        "live_halts": {"scope": "user", "reason": "seeded", "active": True, "created_by": user_id, "created_at": FAR_FUTURE},
        "live_order_audits": {"previous_hash": "GENESIS", "payload_hash": "seeded", "audit_hash": unique, "created_at": FAR_FUTURE},
        "positions_v2": {"symbol": f"SEEDED-{unique}", "base_units": 1.0, "avg_price": 100.0, "notional_usd": 100.0, "fees_paid_usd": 0.0, "created_at": FAR_FUTURE, "updated_at": FAR_FUTURE},
        "refresh_tokens": {"token_hash": unique, "family_id": unique, "revoked": False, "created_at": FAR_FUTURE},
        "risk_metrics": {"total_equity": 10000.0, "max_equity": 10000.0, "equity_floor": 9500.0, "current_drawdown": 0.0, "daily_pnl": 0.0, "positions_value": 0.0, "cash_balance": 10000.0, "timestamp": FAR_FUTURE},
        "risk_settings_history": {"changed_by": user_id, "changes": {"max_daily_loss": {"from": None, "to": 0.02}}, "at": FAR_FUTURE},
        "trades_v2": {"id": unique, "symbol": "BTC-USD", "side": "SELL", "status": "filled", "realized_pnl": 1.0, "created_at": FAR_FUTURE},
        # Heartbeats belong to a worker, not a user: active_bots lists the users whose bot it runs.
        "worker_heartbeats": {
            "worker_id": f"isolation-{unique}",
            "hostname": SEEDED_HOSTNAME,
            "role": "worker",
            "status": "stopped",
            "active_bots": [],
            "active_bot_count": 1,
            "metadata": {},
            "last_heartbeat_at": FAR_FUTURE,
            "stale_after_seconds": 60,
            "updated_at": FAR_FUTURE,
        },
    }
    document = documents[collection]
    if collection != "worker_heartbeats":
        document["user_id"] = user_id
    return document


async def seed(route: "Scoped", owner: Member) -> tuple[dict[str, Any], str]:
    """Insert owner's document for this route. Returns it and the text that shows it was read."""
    document = base_document(route.seed_collection, owner.id)
    if route.marker_field == "active_bots":
        marker: Any = owner.id  # the owner's id is what a worker heartbeat reveals
        document["active_bots"] = [marker]
    else:
        marker = new_marker(route.marker_field)
        document[route.marker_field] = marker
    collection = db[route.seed_collection]
    if route.seed_collection in SINGLETON_COLLECTIONS:
        await collection.update_one({"user_id": owner.id}, {"$set": document}, upsert=True)
    else:
        await collection.insert_one(dict(document))
    return document, EVIDENCE_TEXT.get(route.seed_collection, marker_text(marker))


async def snapshot(user_id: str) -> dict[str, list[dict[str, Any]]]:
    """Every document the user owns, in full (including _id)."""
    state = {"users": await db.users.find({"id": user_id}).sort("_id", 1).to_list(None)}
    for name in USER_COLLECTIONS:
        state[name] = await db[name].find({"user_id": user_id}).sort("_id", 1).to_list(None)
    state["worker_heartbeats"] = await db.worker_heartbeats.find({"active_bots": user_id}).sort("_id", 1).to_list(None)
    return state


def concrete_path(template: str, document: dict[str, Any]) -> str:
    # {id}-style parameters take the id of the owner's seeded document.
    return template.replace("{credential_id}", document.get("id", ""))


# ---------------------------------------------------------------------------------------------- tables


class Scoped(NamedTuple):
    method: str
    path: str
    seed_collection: str
    marker_field: str
    body: dict[str, Any] | None = None
    echoes: bool = True  # the route returns the caller's seeded document, so A's own call shows the marker


class AdminOnly(NamedTuple):
    method: str
    path: str
    body: dict[str, Any] | None = None


class NotUserData(NamedTuple):
    method: str
    path: str
    reason: str


RECONCILE_BODY = {"starting_cash": 10000.0}

USER_SCOPED = [
    Scoped("GET", "/api/trades", "trades_v2", "id"),
    Scoped("GET", "/api/positions", "positions_v2", "symbol"),
    Scoped("GET", "/api/risk-metrics", "risk_metrics", "total_equity"),
    Scoped("GET", "/api/risk/advanced-assessment", "risk_metrics", "daily_pnl"),
    Scoped("GET", "/api/performance/metrics", "trades_v2", "realized_pnl"),
    Scoped("GET", "/api/dashboard/stats", "risk_metrics", "total_equity"),
    Scoped("GET", "/api/bot-config", "bot_configs", "halt_reason"),
    Scoped("GET", "/api/bot-config/history", "risk_settings_history", "changed_by"),
    Scoped("GET", "/api/alerts", "alerts", "message"),
    Scoped("GET", "/api/ledger/entries", "ledger_entries", "symbol"),
    Scoped("GET", "/api/ops/audit-chain/verify", "live_order_audits", "audit_hash"),
    Scoped("GET", "/api/ops/workers", "worker_heartbeats", "active_bots"),
    Scoped("GET", "/api/exchange-keys", "exchange_credentials", "label"),
    Scoped("POST", "/api/bot-config", "bot_configs", "halt_reason", {"max_daily_loss": 0.02}),
    Scoped("POST", "/api/ledger/rebuild", "ledger_entries", "symbol", RECONCILE_BODY),
    Scoped("POST", "/api/ledger/reconcile", "ledger_entries", "symbol", RECONCILE_BODY),
    Scoped("POST", "/api/auth/logout-all", "refresh_tokens", "token_hash", echoes=False),
    Scoped("POST", "/api/bot/start", "bot_configs", "halt_reason", echoes=False),
    Scoped("POST", "/api/bot/stop", "bot_configs", "halt_reason", echoes=False),
    Scoped("POST", "/api/ops/emergency-halt", "live_halts", "reason", {"reason": "isolation test", "scope": "user"}, echoes=False),
    # A member releases only their own self-created user halts; other members' halts need an admin (403, tested in the safety suite).
    Scoped("POST", "/api/ops/emergency-halt/release", "live_halts", "reason", {"scope": "user"}, echoes=False),
    Scoped("POST", "/api/exchange-keys", "exchange_credentials", "label", {"exchange": "kraken", "api_key": "isolation-key-wxyz", "api_secret": "isolation-secret"}, echoes=False),
    Scoped("DELETE", "/api/exchange-keys/{credential_id}", "exchange_credentials", "label", echoes=False),
]

PILOT_ORDER_BODY = {"live_order_id": "isolation-order"}
SYMBOLS_BODY = {"symbols": ["BTC-USD"]}

ADMIN_ONLY = [
    # /api/admin/*: require_admin.
    AdminOnly("POST", "/api/admin/invites", {"expires_in_days": 7}),
    AdminOnly("GET", "/api/admin/invites"),
    AdminOnly("POST", "/api/admin/invites/{invite_id}/revoke"),
    AdminOnly("GET", "/api/admin/members"),
    AdminOnly("POST", "/api/admin/members/{user_id}/suspend", {"reason": "isolation test"}),
    AdminOnly("POST", "/api/admin/members/{user_id}/reinstate"),
    AdminOnly("POST", "/api/admin/members/{user_id}/roles", {"add": [], "remove": []}),
    AdminOnly("GET", "/api/admin/audit"),
    AdminOnly("GET", "/api/admin/client-ip"),
    # Operator-key prefixes: ScopeEnforcementMiddlewareV2 (OPERATOR_KEY_PREFIXES).
    AdminOnly("POST", "/api/live-readonly/snapshot", SYMBOLS_BODY),
    AdminOnly("GET", "/api/live-readonly/status"),
    AdminOnly("POST", "/api/live-readonly/reconcile", SYMBOLS_BODY),
    AdminOnly("GET", "/api/live-readonly/orders"),
    AdminOnly("GET", "/api/live-readonly/fills"),
    AdminOnly("GET", "/api/live-trading/gate"),
    AdminOnly("GET", "/api/live-trading/pilot-readiness"),
    AdminOnly("GET", "/api/live-trading/pilot/pending-reconciliation"),
    AdminOnly("POST", "/api/live-trading/pilot/resolve-reconciliation", PILOT_ORDER_BODY),
    AdminOnly("POST", "/api/live-trading/pilot/report", PILOT_ORDER_BODY),
    AdminOnly("GET", "/api/live-trading/pilot/reports"),
    AdminOnly("GET", "/api/live-trading/pilot/expansion-status"),
    AdminOnly("POST", "/api/live-trading/pilot/signoff", PILOT_ORDER_BODY),
    AdminOnly("GET", "/api/live-trading/pilot/signoffs"),
    AdminOnly("POST", "/api/live-trading/pilot/unresolved-reconciliation-alerts"),
    AdminOnly("POST", "/api/live-trading/market-buy", {"symbol": "BTC-USD", "notional_usd": 5.0}),
    AdminOnly("POST", "/api/live-trading/market-sell", {"symbol": "BTC-USD", "base_units": 0.0001, "reference_price": 50000.0}),
    AdminOnly("POST", "/api/live-trading/orders/{live_order_id}/resolve"),
    AdminOnly("GET", "/api/live-trading/audits"),
    AdminOnly("POST", "/api/live-approvals/challenge", {"side": "BUY", "symbol": "BTC-USD", "notional_usd": 5.0}),
    AdminOnly("GET", "/api/live-approvals"),
    # Ops admin: require_ops_admin (the test turns OPS_ADMIN_ENABLED on, which disables the DEBUG bypass).
    AdminOnly("POST", "/api/ops/indexes/ensure"),
    AdminOnly("POST", "/api/ops/workers/stale-alerts"),
]

NOT_USER_DATA = [
    NotUserData("GET", "/api/trading-mode", "process-wide trading mode from the environment"),
    NotUserData("GET", "/api/market-analysis", "shared market analysis per symbol; no user_id"),
    NotUserData("GET", "/api/technical-indicators/{symbol}", "shared market analysis per symbol; no user_id"),
    NotUserData("GET", "/api/market-data/{symbol}", "public market price for a symbol"),
    NotUserData("POST", "/api/backtests/run", "computed from shared market candles and the request body; reads and stores no user documents"),
    NotUserData("POST", "/api/backtests/walk-forward", "computed from shared market candles and the request body; reads and stores no user documents"),
    NotUserData("GET", "/api/ops/readiness", "system readiness (database ping, settings checks); no user documents"),
]

READS = [route for route in USER_SCOPED if route.method == "GET" or route.echoes]
WRITES = [route for route in USER_SCOPED if route.method != "GET"]


def route_id(route) -> str:
    return f"{route.method} {route.path}"


# ---------------------------------------------------------------------------------------------- tests


def dependency_calls(dependant) -> set:
    calls = set()
    for sub in dependant.dependencies:
        calls.add(sub.call)
        calls |= dependency_calls(sub)
    return calls


def test_every_authenticated_route_is_classified():
    authenticated = set()
    # FastAPI includes routers lazily: app.routes holds the included routers, and iter_route_contexts
    # yields each of their routes with its full path and dependency tree.
    for route in iter_route_contexts(create_app().routes):
        if isinstance(route.original_route, APIRoute) and get_current_user in dependency_calls(route.dependant):
            authenticated |= {(method, route.path) for method in route.methods - {"HEAD", "OPTIONS"}}

    tables = {"USER_SCOPED": USER_SCOPED, "ADMIN_ONLY": ADMIN_ONLY, "NOT_USER_DATA": NOT_USER_DATA}
    seen: dict[tuple[str, str], str] = {}
    for table_name, entries in tables.items():
        for entry in entries:
            key = (entry.method, entry.path)
            assert key not in seen, f"{key} is in both {seen[key]} and {table_name}"
            seen[key] = table_name

    unclassified = sorted(authenticated - set(seen))
    stale = sorted(set(seen) - authenticated)
    assert not unclassified, f"Authenticated routes missing from USER_SCOPED, ADMIN_ONLY or NOT_USER_DATA: {unclassified}"
    assert not stale, f"Classified routes that are not authenticated routes: {stale}"
    for entry in NOT_USER_DATA:
        assert entry.reason.strip(), entry


@pytest.mark.asyncio
@pytest.mark.parametrize("route", READS, ids=route_id)
async def test_member_b_never_sees_member_a_data(route, sealer):
    async with two_members(sealer) as (client, a, b):
        document, shown = await seed(route, a)
        path = concrete_path(route.path, document)

        as_b = await client.request(route.method, path, headers=b.headers, json=route.body)
        assert as_b.status_code == 200, as_b.text
        assert shown not in as_b.text

        # The owner sees the marker, so the check above cannot pass because the route never returns that field.
        as_a = await client.request(route.method, path, headers=a.headers, json=route.body)
        assert as_a.status_code == 200, as_a.text
        assert shown in as_a.text


@pytest.mark.asyncio
@pytest.mark.parametrize("route", WRITES, ids=route_id)
async def test_member_b_mutations_leave_member_a_untouched(route, sealer):
    async with two_members(sealer) as (client, a, b):
        document, _ = await seed(route, a)
        path = concrete_path(route.path, document)
        before = await snapshot(a.id)

        response = await client.request(route.method, path, headers=b.headers, json=route.body)
        # On A's id B gets 404, as if the id did not exist; anything else must run (200) so the check is not vacuous.
        assert response.status_code == (404 if path != route.path else 200), response.text

        assert await snapshot(a.id) == before
        if path != route.path:
            # The id was real: the owner can act on it.
            owner = await client.request(route.method, path, headers=a.headers, json=route.body)
            assert owner.status_code == 200, owner.text


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ADMIN_ONLY, ids=route_id)
async def test_member_gets_403_on_admin_only_routes(route, sealer, monkeypatch):
    # With DEBUG on, OPS_ADMIN_ENABLED on turns off the dev bypass, so require_ops_admin checks the admin role.
    monkeypatch.setattr(api_routes_v3, "OPS_ADMIN_ENABLED", True)
    members: list[Member] = []
    try:
        async with app_client(sealer) as client:
            member = await new_member(client, "m")
            members.append(member)
            # Every non-admin scope, so a 403 can only come from the admin rule and not from a missing scope.
            scopes = [Scope.TRADING_LIVE_EXECUTE.value, Scope.OPS_INDEXES.value]
            await db.users.update_one({"id": member.id}, {"$set": {"scopes": scopes}})
            path = route.path.replace("{invite_id}", uuid.uuid4().hex).replace("{user_id}", member.id).replace("{live_order_id}", uuid.uuid4().hex)
            response = await client.request(route.method, path, headers=member.headers, json=route.body)
        assert response.status_code == 403, response.text
        expected = OPERATOR_KEY_ADMIN_ONLY_MESSAGE if is_operator_key_path(route.path) else ADMIN_GUARD_MESSAGE
        assert response.json()["error"]["message"] == expected
    finally:
        await cleanup(members)
