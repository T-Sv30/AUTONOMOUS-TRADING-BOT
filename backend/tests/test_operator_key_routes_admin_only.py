"""M2 task 8: routes that use the operator's global exchange key are admin-only until M3."""

import os
import uuid

os.environ.setdefault("DEBUG", "True")
os.environ.setdefault("JWT_SECRET", "test-secret-for-operator-key-tests-more-than-32-chars")
os.environ.setdefault("CORS_ORIGINS", "http://localhost:3000")
os.environ.setdefault("MARKET_DATA_SOURCE", "simulated")
os.environ.setdefault("TRADING_MODE", "paper")
os.environ.setdefault("RUNTIME_ROLE", "api")
os.environ.setdefault("API_EMBED_BOT_MANAGER", "false")
os.environ.setdefault("RUN_MONGO_INDEX_BOOTSTRAP", "false")

import httpx
import pytest
from auth_helpers import signup_admin, signup_member

import api_routes_v3
from app_factory import create_app
from app_state import db
from services.authorization_v2 import Scope

MESSAGE = "Live routes use the operator's exchange key and are admin-only until per-member exchange routing (M3)"
PASSWORD = "OperatorKeyTest123!"
CHALLENGE_BODY = {"side": "BUY", "symbol": "BTC-USD", "notional_usd": 5.0}
ORDER_BODY = {"symbol": "BTC-USD", "notional_usd": 5.0}

# One route from each prefix, including ones with no scope requirement of their own.
MEMBER_ROUTES = [
    ("GET", "/api/live-readonly/status", None),
    ("GET", "/api/live-trading/gate", None),
    ("GET", "/api/live-trading/pilot-readiness", None),
    ("GET", "/api/live-approvals", None),
    ("POST", "/api/live-approvals/challenge", CHALLENGE_BODY),
    ("POST", "/api/live-trading/market-buy", ORDER_BODY),
]


def client_from() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://testserver")


async def cleanup(user_id: str, email: str) -> None:
    await db.users.delete_many({"email": email})
    for name in ["auth_failures", "live_order_audits", "live_approval_challenges", "bot_configs", "alerts"]:
        await getattr(db, name).delete_many({"user_id": user_id})


def assert_admin_only(response) -> None:
    assert response.status_code == 403, response.text
    error = response.json()["error"]
    assert error["code"] == "FORBIDDEN"
    assert error["message"] == MESSAGE


@pytest.mark.asyncio
@pytest.mark.parametrize("method,path,body", MEMBER_ROUTES)
async def test_member_gets_403_on_operator_key_routes(method, path, body):
    email = f"opkey-member-{uuid.uuid4().hex}@example.com"
    user_id = None
    try:
        async with client_from() as client:
            signed = await signup_member(client, email, PASSWORD)
            user_id = signed["user"]["id"]
            # Give the member the execute scope so the scope check passes and only the admin rule is under test.
            await db.users.update_one({"id": user_id}, {"$set": {"scopes": [Scope.TRADING_LIVE_EXECUTE.value]}})
            headers = {"Authorization": f"Bearer {signed['access_token']}"}
            response = await client.request(method, path, headers=headers, json=body)
        assert_admin_only(response)
    finally:
        await cleanup(user_id or "", email)


@pytest.mark.asyncio
async def test_member_gets_403_on_live_readonly_status():
    email = f"opkey-readonly-{uuid.uuid4().hex}@example.com"
    user_id = None
    try:
        async with client_from() as client:
            signed = await signup_member(client, email, PASSWORD)
            user_id = signed["user"]["id"]
            response = await client.get("/api/live-readonly/status", headers={"Authorization": f"Bearer {signed['access_token']}"})
        assert_admin_only(response)
    finally:
        await cleanup(user_id or "", email)


@pytest.mark.asyncio
async def test_member_403_is_returned_before_any_route_logic_runs():
    email = f"opkey-nowrite-{uuid.uuid4().hex}@example.com"
    user_id = None
    try:
        async with client_from() as client:
            signed = await signup_member(client, email, PASSWORD)
            user_id = signed["user"]["id"]
            await db.users.update_one({"id": user_id}, {"$set": {"scopes": [Scope.TRADING_LIVE_EXECUTE.value]}})
            headers = {"Authorization": f"Bearer {signed['access_token']}"}
            challenge = await client.post("/api/live-approvals/challenge", headers=headers, json=CHALLENGE_BODY)
            order = await client.post("/api/live-trading/market-buy", headers=headers, json=ORDER_BODY)
        assert_admin_only(challenge)
        assert_admin_only(order)
        assert await db.live_approval_challenges.count_documents({"user_id": user_id}) == 0
        assert await db.live_order_audits.count_documents({"user_id": user_id}) == 0
    finally:
        await cleanup(user_id or "", email)


@pytest.mark.asyncio
async def test_admin_reaches_live_trading_gate():
    email = f"opkey-admin-{uuid.uuid4().hex}@example.com"
    user_id = None
    try:
        async with client_from() as client:
            signed = await signup_admin(client, email, PASSWORD)
            user_id = signed["user"]["id"]
            response = await client.get("/api/live-trading/gate", headers={"Authorization": f"Bearer {signed['access_token']}"})
        assert response.status_code == 200, response.text
        assert "required_adapter" in response.json()
    finally:
        await cleanup(user_id or "", email)


@pytest.mark.asyncio
async def test_admin_only_check_runs_even_in_debug(monkeypatch):
    # is_ops_admin lets everyone through when DEBUG is on and OPS_ADMIN_ENABLED is off. This rule must not.
    monkeypatch.setattr(api_routes_v3, "DEBUG", True)
    monkeypatch.setattr(api_routes_v3, "OPS_ADMIN_ENABLED", False)
    email = f"opkey-debug-{uuid.uuid4().hex}@example.com"
    user_id = None
    try:
        async with client_from() as client:
            signed = await signup_member(client, email, PASSWORD)
            user_id = signed["user"]["id"]
            response = await client.get("/api/live-trading/gate", headers={"Authorization": f"Bearer {signed['access_token']}"})
        assert_admin_only(response)
    finally:
        await cleanup(user_id or "", email)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/live-readonly/status", "/api/live-trading/pilot-readiness", "/api/live-approvals"])
async def test_unauthenticated_request_still_gets_401(path):
    async with client_from() as client:
        response = await client.get(path)
    assert response.status_code == 401, response.text


def test_operator_key_path_matcher():
    from services.scope_enforcement_middleware_v2 import is_operator_key_path

    for path in ["/api/live-approvals", "/api/live-approvals/challenge", "/api/live-readonly/status", "/api/live-trading/gate"]:
        assert is_operator_key_path(path), path
    for path in ["/api/live-approvalsx", "/api/live-approvalsx/challenge", "/api/live-trading", "/api/live-readonly", "/api/bot-config", "/api/ops/readiness", "/live-approvals"]:
        assert not is_operator_key_path(path), path
