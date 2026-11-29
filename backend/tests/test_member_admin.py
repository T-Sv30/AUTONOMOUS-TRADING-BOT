"""M2 task 3: suspension, role grants and the admin audit log."""

import os

os.environ.setdefault("DEBUG", "True")
os.environ.setdefault("JWT_SECRET", "test-secret-for-member-admin-tests-more-than-32-chars")
os.environ.setdefault("CORS_ORIGINS", "http://localhost:3000")
os.environ.setdefault("MARKET_DATA_SOURCE", "simulated")
os.environ.setdefault("TRADING_MODE", "paper")
os.environ.setdefault("RUNTIME_ROLE", "api")
os.environ.setdefault("API_EMBED_BOT_MANAGER", "false")
os.environ.setdefault("RUN_MONGO_INDEX_BOOTSTRAP", "false")

import asyncio
import random
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx
import pytest
from auth_helpers import signup_member
from fakes import FakeDB

from app_factory import create_app
from app_state import db
from services.bot_manager import BotManager
from services.live_pre_submit_safety_service_v2 import LivePreSubmitSafetyServiceV2

PASSWORD = "MemberAdminPassword123!"
ADMIN_ROUTES = [
    ("GET", "/api/admin/members", None),
    ("POST", "/api/admin/members/someone/suspend", {"reason": "abuse"}),
    ("POST", "/api/admin/members/someone/reinstate", None),
    ("POST", "/api/admin/members/someone/roles", {"add": ["trader"], "remove": []}),
    ("GET", "/api/admin/audit", None),
]


def random_ip() -> str:
    return f"10.{random.randint(0, 255)}.{random.randint(0, 255)}.{random.randint(1, 254)}"


@asynccontextmanager
async def client_from():
    transport = httpx.ASGITransport(app=create_app(), client=(random_ip(), 40000))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


def service(database=None):
    # Imported lazily so a missing module fails the test that needs it, not the whole file.
    from services.member_admin_service_v2 import MemberAdminServiceV2

    return MemberAdminServiceV2(database if database is not None else db)


def new_email() -> str:
    return f"member-{uuid.uuid4().hex}@example.com"


def auth(body: dict) -> dict:
    return {"Authorization": f"Bearer {body['access_token']}"}


async def make_member(client) -> tuple[dict, dict]:
    body = await signup_member(client, new_email(), PASSWORD)
    return body["user"], auth(body)


async def make_admin(client) -> tuple[dict, dict]:
    user, headers = await make_member(client)
    await db.users.update_one({"id": user["id"]}, {"$addToSet": {"roles": "admin"}})
    return user, headers


async def cleanup(*users: dict) -> None:
    for user in users:
        await db.users.delete_many({"id": user["id"]})
        await db.auth_failures.delete_many({"email": user["email"]})
        for name in ["bot_configs", "live_halts", "admin_audit"]:
            await getattr(db, name).delete_many({"user_id": user["id"]})
        await db.admin_audit.delete_many({"$or": [{"admin_id": user["id"]}, {"target_user_id": user["id"]}]})


async def suspend_via_api(client, admin_headers: dict, user_id: str):
    return await client.post(f"/api/admin/members/{user_id}/suspend", json={"reason": "abuse"}, headers=admin_headers)


@pytest.mark.asyncio
async def test_suspended_member_gets_403_on_next_call():
    async with client_from() as client:
        admin, admin_headers = await make_admin(client)
        member, member_headers = await make_member(client)
        try:
            assert (await client.get("/api/bot-config", headers=member_headers)).status_code == 200
            response = await suspend_via_api(client, admin_headers, member["id"])
            assert response.status_code == 200, response.text
            after = await client.get("/api/live-approvals", headers=member_headers)
            assert after.status_code == 403, after.text
            assert after.json()["error"]["message"] == "Account suspended"
            assert (await client.get("/api/bot-config", headers=member_headers)).status_code == 403
            # The scope middleware guards live routes; it must answer the same way.
            live = await client.get("/api/live-readonly/status", headers=member_headers)
            assert live.status_code == 403
            assert live.json()["error"]["message"] == "Account suspended"
            login = await client.post("/api/auth/login", json={"email": member["email"], "password": PASSWORD})
            assert login.status_code == 401
            assert login.json()["error"]["message"] == "Invalid credentials"
        finally:
            await cleanup(admin, member)


@pytest.mark.asyncio
async def test_suspension_stops_bots_and_halts_live_orders():
    async with client_from() as client:
        admin, admin_headers = await make_admin(client)
        member, _ = await make_member(client)
        try:
            await db.bot_configs.update_one({"user_id": member["id"]}, {"$set": {"user_id": member["id"], "is_active": True}}, upsert=True)
            response = await suspend_via_api(client, admin_headers, member["id"])
            assert response.status_code == 200, response.text
            config = await db.bot_configs.find_one({"user_id": member["id"]})
            assert config["is_active"] is False
            assert config["halt_reason"] == "account_suspended"
            halt = await db.live_halts.find_one({"scope": "user", "user_id": member["id"], "active": True})
            assert halt is not None
            result = await LivePreSubmitSafetyServiceV2(db).safe_check(member["id"])
            assert result["allowed"] is False
        finally:
            await cleanup(admin, member)


@pytest.mark.asyncio
async def test_admin_cannot_suspend_self_or_last_admin():
    fake = FakeDB()
    now = datetime.now(UTC).isoformat()
    for user_id, roles in [("admin-1", ["admin"]), ("admin-2", ["admin"]), ("m1", ["member"])]:
        await fake.users.insert_one({"id": user_id, "email": f"{user_id}@example.com", "roles": roles, "status": "active", "token_version": 0, "created_at": now})
    admin_1 = await fake.users.find_one({"id": "admin-1"})
    svc = service(fake)

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as self_error:
        await svc.suspend(admin_1, "admin-1", "oops")
    assert self_error.value.status_code == 400

    # admin-1 suspends admin-2: allowed, admin-1 is still active.
    await svc.suspend(admin_1, "admin-2", "left the team")
    # Now admin-1 is the last active admin; a second admin (suspended) cannot act, so use a fresh actor record.
    actor = {"id": "someone-else", "roles": ["admin"]}
    with pytest.raises(HTTPException) as last_error:
        await svc.suspend(actor, "admin-1", "last one")
    assert last_error.value.status_code == 400
    assert (await fake.users.find_one({"id": "admin-1"}))["status"] == "active"
    with pytest.raises(HTTPException) as role_error:
        await svc.set_roles(actor, "admin-1", set(), {"admin"})
    assert role_error.value.status_code == 400
    with pytest.raises(HTTPException) as bad_role:
        await svc.set_roles(actor, "m1", {"superuser"}, set())
    assert bad_role.value.status_code == 400


@pytest.mark.asyncio
async def test_trader_role_grant_unlocks_live_execute_scope():
    async with client_from() as client:
        admin, admin_headers = await make_admin(client)
        member, member_headers = await make_member(client)
        body = {"side": "BUY", "symbol": "BTC-USD", "notional_usd": 10}
        try:
            before = await client.post("/api/live-approvals/challenge", json=body, headers=member_headers)
            assert before.status_code == 403, before.text
            grant = await client.post(f"/api/admin/members/{member['id']}/roles", json={"add": ["trader"], "remove": []}, headers=admin_headers)
            assert grant.status_code == 200, grant.text
            assert "trader" in grant.json()["user"]["roles"]
            after = await client.post("/api/live-approvals/challenge", json=body, headers=member_headers)
            # The scope now passes; the member is still stopped by the admin-only rule (M2 task 8).
            assert after.status_code == 403, after.text
            assert "Missing required scope" not in after.json()["error"]["message"]
        finally:
            await db.live_approval_challenges.delete_many({"user_id": member["id"]})
            await cleanup(admin, member)


class QuietHeartbeat:
    def __getattr__(self, name):
        async def call(*args, **kwargs):
            return 0 if name == "release_all_owned_bots" else True

        return call


@pytest.mark.asyncio
async def test_bot_manager_skips_suspended_users():
    fake = FakeDB()
    await fake.users.insert_one({"id": "u-active", "status": "active"})
    await fake.users.insert_one({"id": "u-suspended", "status": "suspended"})
    await fake.bot_configs.insert_one({"user_id": "u-active", "is_active": True})
    await fake.bot_configs.insert_one({"user_id": "u-suspended", "is_active": True})
    manager = BotManager(db=fake, heartbeat=QuietHeartbeat())
    manager.POLL_SECONDS = 0.01
    started: list[str] = []

    async def record_start(user_id: str):
        started.append(user_id)
        manager.running = False

    manager.start_bot = record_start
    await asyncio.wait_for(manager.start_manager(), timeout=10)
    assert started == ["u-active"]


@pytest.mark.asyncio
async def test_every_admin_action_is_audited():
    fake = FakeDB()
    now = datetime.now(UTC).isoformat()
    for user_id, roles in [("admin-1", ["admin"]), ("admin-2", ["admin"]), ("m1", ["member"])]:
        await fake.users.insert_one({"id": user_id, "email": f"{user_id}@example.com", "roles": roles, "status": "active", "token_version": 0, "created_at": now})
    admin = await fake.users.find_one({"id": "admin-1"})
    svc = service(fake)

    await svc.suspend(admin, "m1", "abuse")
    assert len(fake.admin_audit.docs) == 1
    await svc.reinstate(admin, "m1")
    assert len(fake.admin_audit.docs) == 2
    await svc.set_roles(admin, "m1", {"trader"}, set())
    assert len(fake.admin_audit.docs) == 3
    assert [row["action"] for row in fake.admin_audit.docs] == ["suspend", "reinstate", "set_roles"]
    for row in fake.admin_audit.docs:
        assert row["admin_id"] == "admin-1"
        assert row["target_user_id"] == "m1"
        assert row["id"] and row["at"] and "details" in row
    assert (await fake.users.find_one({"id": "m1"}))["status"] == "active"
    listed = await svc.list_members(10)
    assert {m["id"] for m in listed} == {"admin-1", "admin-2", "m1"}
    assert all("status" in m and "created_at" in m for m in listed)


@pytest.mark.asyncio
async def test_member_cannot_call_admin_routes():
    async with client_from() as client:
        member, headers = await make_member(client)
        try:
            for method, path, body in ADMIN_ROUTES:
                response = await client.request(method, path, json=body, headers=headers)
                assert response.status_code == 403, f"{method} {path}: {response.status_code} {response.text}"
        finally:
            await cleanup(member)


@pytest.mark.asyncio
async def test_suspended_status_alone_gives_403_with_an_unbumped_token():
    """Seed status directly: token_version is unchanged, so only the status checks can produce the 403."""
    async with client_from() as client:
        member, headers = await make_member(client)
        try:
            await db.users.update_one({"id": member["id"]}, {"$set": {"status": "suspended"}})
            stored = await db.users.find_one({"id": member["id"]})
            assert stored.get("token_version", 0) == 0
            # Depends only on get_current_user.
            plain = await client.get("/api/bot-config", headers=headers)
            assert plain.status_code == 403, plain.text
            assert plain.json()["error"]["message"] == "Account suspended"
        finally:
            await cleanup(member)


@pytest.mark.asyncio
async def test_scope_middleware_alone_refuses_a_suspended_user():
    """The handler has no auth dependency, so only the middleware's own suspended check can give this 403."""
    from fastapi import FastAPI

    from services.scope_enforcement_middleware_v2 import ScopeEnforcementMiddlewareV2

    mini = FastAPI()
    mini.add_middleware(ScopeEnforcementMiddlewareV2)

    @mini.get("/api/ops/readiness")
    async def readiness():
        return {"ok": True}

    async with client_from() as client:
        member, headers = await make_member(client)
    try:
        transport = httpx.ASGITransport(app=mini, client=(random_ip(), 40000))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as mini_client:
            assert (await mini_client.get("/api/ops/readiness", headers=headers)).status_code == 200
            await db.users.update_one({"id": member["id"]}, {"$set": {"status": "suspended"}})
            response = await mini_client.get("/api/ops/readiness", headers=headers)
        # token_version is unbumped and the token valid: without the middleware check this would be 200.
        assert response.status_code == 403, response.text
        assert response.json()["error"]["message"] == "Account suspended"
    finally:
        await cleanup(member)


@pytest.mark.asyncio
async def test_reinstate_leaves_the_user_halt_in_place():
    async with client_from() as client:
        admin, admin_headers = await make_admin(client)
        member, _ = await make_member(client)
        try:
            assert (await suspend_via_api(client, admin_headers, member["id"])).status_code == 200
            response = await client.post(f"/api/admin/members/{member['id']}/reinstate", headers=admin_headers)
            assert response.status_code == 200, response.text
            assert (await db.users.find_one({"id": member["id"]}))["status"] == "active"
            halt = await db.live_halts.find_one({"scope": "user", "user_id": member["id"], "active": True})
            assert halt is not None
            assert (await LivePreSubmitSafetyServiceV2(db).safe_check(member["id"]))["allowed"] is False
        finally:
            await cleanup(admin, member)
