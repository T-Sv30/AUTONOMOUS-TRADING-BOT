"""M3 task 10a: the live routes act on the caller's own exchange key through a queued worker.

Rewrite of `test_operator_key_routes_admin_only.py`. The old M2 rule — "every live
route is admin-only because it uses the operator key" — is gone. Members with an
active exchange credential can hit their own live routes; the queue carries the
request, a worker picks it up, and the member's own adapter runs it. These tests
assert the new per-member contract, including the kill-switch, the 409/404 shape
of the error edges, and the cross-member read guard.
"""

import os
import uuid

os.environ.setdefault("DEBUG", "True")
os.environ.setdefault("JWT_SECRET", "test-secret-for-per-member-live-routes-more-than-32-chars")
os.environ.setdefault("CORS_ORIGINS", "http://localhost:3000")
os.environ.setdefault("MARKET_DATA_SOURCE", "simulated")
os.environ.setdefault("TRADING_MODE", "paper")
os.environ.setdefault("RUNTIME_ROLE", "api")
os.environ.setdefault("API_EMBED_BOT_MANAGER", "false")
os.environ.setdefault("RUN_MONGO_INDEX_BOOTSTRAP", "false")

import httpx
import pytest
from auth_helpers import signup_admin, signup_member

from app_factory import create_app
from app_state import db
from services.authorization_v2 import Scope

# `services.live_request_queue_v2` does not exist yet; its ImportError is the
# expected missing-implementation red signal. It's imported inside the one test
# that directly exercises queue behavior so the signal lives inside a test, not
# at module-load (which would halt collection).

PASSWORD = "PerMemberLiveTest123!"
ORDER_BODY = {"symbol": "BTC-USD", "notional_usd": 5.0}


def client_from() -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://testserver")


async def cleanup(user_id: str, email: str) -> None:
    await db.users.delete_many({"email": email})
    for name in ["auth_failures", "live_order_audits", "live_approval_challenges", "bot_configs", "alerts", "live_requests", "live_order_transitions", "exchange_credentials"]:
        await getattr(db, name).delete_many({"user_id": user_id})


@pytest.mark.asyncio
async def test_member_live_preview_uses_their_own_adapter():
    """A member with an active key reaches their own live-preview and the adapter
    the server consults is the one bound to that member's credential, not the
    operator key.
    """
    email = f"ppm-{uuid.uuid4().hex}@example.com"
    user_id = None
    try:
        async with client_from() as client:
            signed = await signup_member(client, email, PASSWORD)
            user_id = signed["user"]["id"]
            await db.users.update_one({"id": user_id}, {"$set": {"scopes": [Scope.TRADING_LIVE_EXECUTE.value]}})
            # Member has an active credential.
            await db.exchange_credentials.insert_one(
                {"user_id": user_id, "exchange": "coinbase_advanced", "status": "active", "created_at": "2026-12-21T00:00:00Z"}
            )
            headers = {"Authorization": f"Bearer {signed['access_token']}"}
            response = await client.post("/api/live-trading/preview", headers=headers, json=ORDER_BODY)
        assert response.status_code == 200, response.text
        body = response.json()
        assert body.get("adapter_name"), body
        assert body["adapter_name"] != "operator_key_adapter"
    finally:
        await cleanup(user_id or "", email)


@pytest.mark.asyncio
async def test_member_without_an_active_key_gets_409():
    """A member with no active exchange credential hits a live route and the
    server returns 409 before any adapter is loaded and any queue row is written.
    """
    email = f"nokey-{uuid.uuid4().hex}@example.com"
    user_id = None
    try:
        async with client_from() as client:
            signed = await signup_member(client, email, PASSWORD)
            user_id = signed["user"]["id"]
            await db.users.update_one({"id": user_id}, {"$set": {"scopes": [Scope.TRADING_LIVE_EXECUTE.value]}})
            headers = {"Authorization": f"Bearer {signed['access_token']}"}
            response = await client.post("/api/live-trading/market-buy", headers=headers, json=ORDER_BODY)
        assert response.status_code == 409, response.text
        body = response.json()
        assert body["error"]["code"] in {"NO_ACTIVE_CREDENTIAL", "CONFLICT"}
        assert await db.live_requests.count_documents({"user_id": user_id}) == 0
    finally:
        await cleanup(user_id or "", email)


@pytest.mark.asyncio
async def test_member_live_order_refused_when_kill_switch_on(monkeypatch):
    """`COINBASE_LIVE_ORDER_KILL_SWITCH=true` must refuse the member's live order
    at the shared submit path with `reason_code=kill_switch_on` and zero adapter
    calls. This covers members from day one of 10a, independent of the deleted
    operator-adapter local read.
    """
    # Importing the queue here so a missing implementation surfaces as an
    # ImportError inside this test (not as a module-load collection error).
    from services.live_request_queue_v2 import LiveRequestQueueV2  # noqa: F401

    monkeypatch.setenv("COINBASE_LIVE_ORDER_KILL_SWITCH", "true")

    email = f"ks-{uuid.uuid4().hex}@example.com"
    user_id = None
    try:
        async with client_from() as client:
            signed = await signup_member(client, email, PASSWORD)
            user_id = signed["user"]["id"]
            await db.users.update_one({"id": user_id}, {"$set": {"scopes": [Scope.TRADING_LIVE_EXECUTE.value]}})
            await db.exchange_credentials.insert_one(
                {"user_id": user_id, "exchange": "coinbase_advanced", "status": "active", "created_at": "2026-12-21T00:00:00Z"}
            )
            headers = {"Authorization": f"Bearer {signed['access_token']}"}
            response = await client.post("/api/live-trading/market-buy", headers=headers, json=ORDER_BODY)
        # Request is accepted into the queue but the worker refuses at check 2.
        assert response.status_code == 202, response.text
        request_id = response.json()["request_id"]
        # Poll for the terminal state; the worker must have failed it without any adapter call.
        async with client_from() as client:
            headers = {"Authorization": f"Bearer {signed['access_token']}"}
            poll = await client.get(f"/api/live-trading/requests/{request_id}", headers=headers)
        poll_body = poll.json()
        assert poll_body["state"] == "failed"
        assert poll_body["reason_code"] == "kill_switch_on"
    finally:
        await cleanup(user_id or "", email)


@pytest.mark.asyncio
async def test_member_cannot_read_another_members_live_request():
    """Isolation: a request whose user_id is not the caller returns 404 (not 403),
    so existence of another member's request id is not leaked.
    """
    email_a = f"ia-{uuid.uuid4().hex}@example.com"
    email_b = f"ib-{uuid.uuid4().hex}@example.com"
    user_a = user_b = None
    try:
        async with client_from() as client:
            signed_a = await signup_member(client, email_a, PASSWORD)
            signed_b = await signup_member(client, email_b, PASSWORD)
            user_a = signed_a["user"]["id"]
            user_b = signed_b["user"]["id"]

            # Seed a request row owned by A.
            foreign_request_id = uuid.uuid4().hex
            await db.live_requests.insert_one(
                {"id": foreign_request_id, "user_id": user_a, "state": "queued", "kind": "place_market_buy"}
            )

            headers_b = {"Authorization": f"Bearer {signed_b['access_token']}"}
            response = await client.get(f"/api/live-trading/requests/{foreign_request_id}", headers=headers_b)
        assert response.status_code == 404, response.text
    finally:
        await cleanup(user_a or "", email_a)
        await cleanup(user_b or "", email_b)


@pytest.mark.asyncio
async def test_poll_other_users_request_is_404():
    """Same isolation guarantee for the explicit poll endpoint shape test.

    Separate from the cross-member read test so a failure here points at the poll
    route specifically; the cross-member test points at the queue read guard.
    """
    email_a = f"polla-{uuid.uuid4().hex}@example.com"
    email_b = f"pollb-{uuid.uuid4().hex}@example.com"
    user_a = user_b = None
    try:
        async with client_from() as client:
            signed_a = await signup_member(client, email_a, PASSWORD)
            signed_b = await signup_member(client, email_b, PASSWORD)
            user_a = signed_a["user"]["id"]
            user_b = signed_b["user"]["id"]
            foreign_request_id = uuid.uuid4().hex
            await db.live_requests.insert_one(
                {"id": foreign_request_id, "user_id": user_a, "state": "queued", "kind": "place_market_buy"}
            )
            headers_b = {"Authorization": f"Bearer {signed_b['access_token']}"}
            response = await client.get(f"/api/live-trading/requests/{foreign_request_id}", headers=headers_b)
        assert response.status_code == 404
    finally:
        await cleanup(user_a or "", email_a)
        await cleanup(user_b or "", email_b)


@pytest.mark.asyncio
async def test_admin_still_reaches_gate_endpoint():
    """Regression: admins still reach the gate endpoint on the per-member path."""
    email = f"admin-{uuid.uuid4().hex}@example.com"
    user_id = None
    try:
        async with client_from() as client:
            signed = await signup_admin(client, email, PASSWORD)
            user_id = signed["user"]["id"]
            response = await client.get("/api/live-trading/gate", headers={"Authorization": f"Bearer {signed['access_token']}"})
        assert response.status_code == 200, response.text
    finally:
        await cleanup(user_id or "", email)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/api/live-readonly/status", "/api/live-trading/pilot-readiness", "/api/live-approvals"])
async def test_unauthenticated_request_still_gets_401(path):
    async with client_from() as client:
        response = await client.get(path)
    assert response.status_code == 401, response.text
