import asyncio
import os
import uuid
from datetime import UTC, datetime

os.environ.setdefault("DEBUG", "True")
os.environ.setdefault("JWT_SECRET", "test-secret-for-live-state-tests-more-than-32-chars")
os.environ.setdefault("CORS_ORIGINS", "http://localhost:3000")
os.environ.setdefault("LIVE_REQUIRE_FRESH_RECONCILIATION", "True")
os.environ.setdefault("LIVE_MAX_RECONCILIATION_AGE_SECONDS", "300")
os.environ.setdefault("MARKET_DATA_SOURCE", "simulated")
os.environ.setdefault("TRADING_MODE", "paper")
os.environ.setdefault("RUNTIME_ROLE", "api")
os.environ.setdefault("API_EMBED_BOT_MANAGER", "false")
os.environ.setdefault("RUN_MONGO_INDEX_BOOTSTRAP", "false")

import httpx
import pytest
from auth_helpers import signup_admin, signup_member
from fakes import FakeDB

import api_routes_v3
import auth_core
from app_factory import create_app
from app_state import db
from services.live_approval_challenge_service_v2 import LiveApprovalChallengeServiceV2
from services.live_order_audit_service_v2 import LiveOrderAuditServiceV2
from services.live_order_state_service_v2 import LiveOrderState, LiveOrderStateError, LiveOrderStateServiceV2
from services.live_pre_submit_safety_service_v2 import LivePreSubmitSafetyError, LivePreSubmitSafetyServiceV2
from services.live_trading_gate_v2 import LiveTradingGateConfig, LiveTradingGateV2
from services.live_trading_service_v2 import LiveTradingServiceV2
from services.mongo_indexes_v2 import MongoIndexServiceV2


async def cleanup(user_id: str):
    await db.live_order_transitions.delete_many({"user_id": user_id})
    await db.live_readonly_reports.delete_many({"user_id": user_id})
    await db.live_halts.delete_many({"user_id": user_id})
    await db.live_halts.delete_many({"scope": "global"})


@pytest.mark.asyncio
async def test_live_order_state_machine_hash_chain_and_invalid_transition_detection():
    user_id = "state-user-1"
    service = LiveOrderStateServiceV2(db)
    try:
        created = await service.create_order(user_id=user_id, symbol="BTC-USD", side="BUY", notional_usd=5, request_id="req-1")
        assert created["state"] == LiveOrderState.REQUESTED.value
        await service.transition(order_id=created["order_id"], next_state=LiveOrderState.GATE_CHECKED.value, reason="gate ok")
        await service.transition(order_id=created["order_id"], next_state=LiveOrderState.RISK_CHECKED.value, reason="risk ok")
        await service.transition(order_id=created["order_id"], next_state=LiveOrderState.APPROVAL_REQUIRED.value, reason="approval required")
        await service.transition(order_id=created["order_id"], next_state=LiveOrderState.APPROVED.value, reason="approved")

        verified = await service.verify_chain(created["order_id"])
        assert verified["status"] == "ok"
        assert verified["checked_records"] == 5

        with pytest.raises(LiveOrderStateError):
            await service.transition(order_id=created["order_id"], next_state=LiveOrderState.RECONCILED.value, reason="invalid skip")
    finally:
        await cleanup(user_id)


@pytest.mark.asyncio
async def test_pre_submit_safety_blocks_without_fresh_reconciliation():
    user_id = "safety-user-no-recon"
    try:
        result = await LivePreSubmitSafetyServiceV2(db).safe_check(user_id)
        assert result["allowed"] is False
        assert "fresh live-readonly reconciliation" in result["reason"]
    finally:
        await cleanup(user_id)


@pytest.mark.asyncio
async def test_pre_submit_safety_allows_with_fresh_reconciliation_and_no_unresolved_order():
    user_id = "safety-user-fresh"
    try:
        await db.live_readonly_reports.insert_one({"user_id": user_id, "checked_at": datetime.now(UTC).isoformat(), "status": "ok"})
        result = await LivePreSubmitSafetyServiceV2(db).safe_check(user_id)
        assert result["allowed"] is True
    finally:
        await cleanup(user_id)


@pytest.mark.asyncio
async def test_pre_submit_safety_blocks_unresolved_live_order():
    user_id = "safety-user-unresolved"
    states = LiveOrderStateServiceV2(db)
    try:
        await db.live_readonly_reports.insert_one({"user_id": user_id, "checked_at": datetime.now(UTC).isoformat(), "status": "ok"})
        await states.create_order(user_id=user_id, symbol="BTC-USD", side="BUY", notional_usd=5)
        result = await LivePreSubmitSafetyServiceV2(db).safe_check(user_id)
        assert result["allowed"] is False
        assert "unresolved live order" in result["reason"]
    finally:
        await cleanup(user_id)


@pytest.mark.asyncio
async def test_pre_submit_safety_blocks_active_halt():
    user_id = "safety-user-halt"
    safety = LivePreSubmitSafetyServiceV2(db)
    try:
        await db.live_readonly_reports.insert_one({"user_id": user_id, "checked_at": datetime.now(UTC).isoformat(), "status": "ok"})
        await safety.create_halt(user_id=user_id, scope="user", reason="test halt", created_by="pytest")
        result = await safety.safe_check(user_id)
        assert result["allowed"] is False
        assert "halt" in result["reason"]
    finally:
        await cleanup(user_id)


async def signup(client: httpx.AsyncClient, email: str, admin: bool = False):
    body = await (signup_admin if admin else signup_member)(client, email, "HaltTestPassword123!")
    return body["user"]["id"], {"Authorization": f"Bearer {body['access_token']}"}


async def cleanup_route_user(user_id: str | None, email: str):
    await db.users.delete_many({"email": email})
    if user_id:
        await cleanup(user_id)
        for collection_name in ["bot_configs", "alerts", "auth_failures"]:
            await getattr(db, collection_name).delete_many({"user_id": user_id})


async def fresh_reconciliation(user_id: str):
    await db.live_readonly_reports.insert_one({"user_id": user_id, "checked_at": datetime.now(UTC).isoformat(), "status": "ok"})


@pytest.mark.asyncio
async def test_emergency_halt_blocks_live_orders_until_released():
    email = f"halt-user-{uuid.uuid4().hex}@example.com"
    user_id = None
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://testserver") as client:
            user_id, headers = await signup(client, email)
            await fresh_reconciliation(user_id)
            assert (await LivePreSubmitSafetyServiceV2(db).safe_check(user_id))["allowed"] is True

            halted = await client.post("/api/ops/emergency-halt", headers=headers, json={"reason": "pytest emergency"})
            assert halted.status_code == 200, halted.text

            # A fresh service instance stands in for a restart: the halt lives in the database.
            blocked = await LivePreSubmitSafetyServiceV2(db).safe_check(user_id)
            assert blocked["allowed"] is False, blocked
            assert "halt" in blocked["reason"]
            halt = await db.live_halts.find_one({"user_id": user_id, "active": True}, {"_id": 0})
            assert halt["scope"] == "user"
            assert halt["created_by"] == user_id
            assert halt["reason"] == "pytest emergency"

            released = await client.post("/api/ops/emergency-halt/release", headers=headers, json={"scope": "user"})
            assert released.status_code == 200, released.text
            assert released.json()["released_count"] == 1

        assert (await LivePreSubmitSafetyServiceV2(db).safe_check(user_id))["allowed"] is True
        record = await db.live_halts.find_one({"user_id": user_id}, {"_id": 0})
        assert record["active"] is False
        assert record["released_by"] == user_id
        assert record["released_at"]
        assert await db.alerts.find_one({"user_id": user_id, "type": "operator_emergency_halt_released"})
    finally:
        await cleanup_route_user(user_id, email)


@pytest.mark.asyncio
async def test_global_emergency_halt_blocks_a_different_user():
    admin_email = f"halt-admin-{uuid.uuid4().hex}@example.com"
    other_email = f"halt-other-{uuid.uuid4().hex}@example.com"
    admin_id = other_id = None
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://testserver") as client:
            admin_id, admin_headers = await signup(client, admin_email, admin=True)
            other_id, _ = await signup(client, other_email)
            await fresh_reconciliation(other_id)

            halted = await client.post("/api/ops/emergency-halt", headers=admin_headers, json={"reason": "pytest global", "scope": "global"})
            assert halted.status_code == 200, halted.text

            blocked = await LivePreSubmitSafetyServiceV2(db).safe_check(other_id)
            assert blocked["allowed"] is False, blocked
            assert "halt" in blocked["reason"]

            released = await client.post("/api/ops/emergency-halt/release", headers=admin_headers, json={"scope": "global"})
            assert released.status_code == 200, released.text
            assert released.json()["released_count"] == 1

        assert (await LivePreSubmitSafetyServiceV2(db).safe_check(other_id))["allowed"] is True
    finally:
        await cleanup_route_user(admin_id, admin_email)
        await cleanup_route_user(other_id, other_email)


@pytest.mark.asyncio
async def test_member_cannot_create_a_global_halt_with_ops_admin_enabled(monkeypatch):
    monkeypatch.setattr(api_routes_v3, "OPS_ADMIN_ENABLED", True)
    email = f"halt-non-admin-{uuid.uuid4().hex}@example.com"
    user_id = None
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://testserver") as client:
            user_id, headers = await signup(client, email)

            global_halt = await client.post("/api/ops/emergency-halt", headers=headers, json={"reason": "not allowed", "scope": "global"})
            assert global_halt.status_code == 403, global_halt.text
            assert await db.live_halts.count_documents({"scope": "global", "active": True}) == 0

            own_halt = await client.post("/api/ops/emergency-halt", headers=headers, json={"reason": "self halt"})
            assert own_halt.status_code == 200, own_halt.text
        assert await db.live_halts.count_documents({"user_id": user_id, "active": True}) == 1
    finally:
        await cleanup_route_user(user_id, email)


def debug_bypass_on(monkeypatch):
    """The shipped .env.example: DEBUG on, OPS_ADMIN_ENABLED off, so is_ops_admin lets every caller through."""
    monkeypatch.setattr(api_routes_v3, "DEBUG", True)
    monkeypatch.setattr(api_routes_v3, "OPS_ADMIN_ENABLED", False)
    assert api_routes_v3.is_ops_admin({"id": "m", "roles": ["member"]}) is True


@pytest.mark.asyncio
async def test_member_cannot_create_a_global_halt_under_the_debug_bypass(monkeypatch):
    debug_bypass_on(monkeypatch)
    email = f"halt-debug-global-{uuid.uuid4().hex}@example.com"
    user_id = None
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://testserver") as client:
            user_id, headers = await signup(client, email)
            response = await client.post("/api/ops/emergency-halt", headers=headers, json={"reason": "not allowed", "scope": "global"})
        assert response.status_code == 403, response.text
        assert await db.live_halts.count_documents({"scope": "global", "active": True}) == 0
    finally:
        await cleanup_route_user(user_id, email)


@pytest.mark.asyncio
async def test_debug_bypass_does_not_let_a_member_release_other_halts(monkeypatch):
    debug_bypass_on(monkeypatch)
    member_email = f"halt-member-{uuid.uuid4().hex}@example.com"
    other_email = f"halt-victim-{uuid.uuid4().hex}@example.com"
    member_id = other_id = None
    safety = LivePreSubmitSafetyServiceV2(db)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://testserver") as client:
            member_id, headers = await signup(client, member_email)
            other_id, _ = await signup(client, other_email)
            await safety.create_halt(user_id=None, scope="global", reason="pytest global", created_by="pytest-admin")
            await safety.create_halt(user_id=other_id, scope="user", reason="victim halt", created_by=other_id)

            global_release = await client.post("/api/ops/emergency-halt/release", headers=headers, json={"scope": "global"})
            assert global_release.status_code == 403, global_release.text
            other_release = await client.post("/api/ops/emergency-halt/release", headers=headers, json={"scope": "user", "user_id": other_id})
            assert other_release.status_code == 403, other_release.text

        assert await db.live_halts.count_documents({"scope": "global", "active": True}) == 1
        assert await db.live_halts.count_documents({"user_id": other_id, "active": True}) == 1
    finally:
        await cleanup_route_user(member_id, member_email)
        await cleanup_route_user(other_id, other_email)


@pytest.mark.asyncio
async def test_reinstated_member_cannot_release_the_suspension_halt(monkeypatch):
    debug_bypass_on(monkeypatch)
    admin_email = f"halt-suspend-admin-{uuid.uuid4().hex}@example.com"
    member_email = f"halt-suspended-{uuid.uuid4().hex}@example.com"
    admin_id = member_id = None
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://testserver") as client:
            admin_id, admin_headers = await signup(client, admin_email, admin=True)
            member_id, _ = await signup(client, member_email)
            suspended = await client.post(f"/api/admin/members/{member_id}/suspend", headers=admin_headers, json={"reason": "pytest"})
            assert suspended.status_code == 200, suspended.text
            reinstated = await client.post(f"/api/admin/members/{member_id}/reinstate", headers=admin_headers)
            assert reinstated.status_code == 200, reinstated.text
            # Suspension bumped token_version: a fresh token for the reinstated member.
            member_headers = {"Authorization": f"Bearer {auth_core.token_for(await db.users.find_one({'id': member_id}))}"}

            release = await client.post("/api/ops/emergency-halt/release", headers=member_headers, json={"scope": "user"})
            assert release.status_code == 403, release.text
            assert await db.live_halts.count_documents({"user_id": member_id, "active": True, "reason": "account_suspended"}) == 1

            # Their own halt on top of it: they can release that one, never the admin's.
            own = await client.post("/api/ops/emergency-halt", headers=member_headers, json={"reason": "self halt"})
            assert own.status_code == 200, own.text
            partial = await client.post("/api/ops/emergency-halt/release", headers=member_headers, json={"scope": "user"})
            assert partial.status_code == 200, partial.text
            assert partial.json()["released_count"] == 1
            assert await db.live_halts.count_documents({"user_id": member_id, "active": True, "reason": "account_suspended"}) == 1
    finally:
        await cleanup_route_user(admin_id, admin_email)
        await cleanup_route_user(member_id, member_email)
        if admin_id:
            await db.admin_audit.delete_many({"admin_id": admin_id})


@pytest.mark.asyncio
async def test_member_releases_a_halt_they_created(monkeypatch):
    for ops_admin_enabled in (False, True):
        monkeypatch.setattr(api_routes_v3, "DEBUG", True)
        monkeypatch.setattr(api_routes_v3, "OPS_ADMIN_ENABLED", ops_admin_enabled)
        email = f"halt-self-{uuid.uuid4().hex}@example.com"
        user_id = None
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://testserver") as client:
                user_id, headers = await signup(client, email)
                own = await client.post("/api/ops/emergency-halt", headers=headers, json={"reason": "self halt"})
                assert own.status_code == 200, own.text
                release = await client.post("/api/ops/emergency-halt/release", headers=headers, json={"scope": "user"})
                assert release.status_code == 200, release.text
                assert release.json()["released_count"] == 1
            assert await db.live_halts.count_documents({"user_id": user_id, "active": True}) == 0
        finally:
            await cleanup_route_user(user_id, email)


@pytest.mark.asyncio
async def test_admin_releases_every_kind_of_halt(monkeypatch):
    for debug, ops_admin_enabled in ((True, False), (False, False), (False, True)):
        monkeypatch.setattr(api_routes_v3, "DEBUG", debug)
        monkeypatch.setattr(api_routes_v3, "OPS_ADMIN_ENABLED", ops_admin_enabled)
        admin_email = f"halt-releaser-{uuid.uuid4().hex}@example.com"
        member_email = f"halt-released-{uuid.uuid4().hex}@example.com"
        admin_id = member_id = None
        safety = LivePreSubmitSafetyServiceV2(db)
        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://testserver") as client:
                admin_id, admin_headers = await signup(client, admin_email, admin=True)
                member_id, _ = await signup(client, member_email)
                await safety.create_halt(user_id=None, scope="global", reason="pytest global", created_by=admin_id)
                await safety.create_halt(user_id=member_id, scope="user", reason="member halt", created_by=member_id)
                await safety.create_halt(user_id=member_id, scope="user", reason="account_suspended", created_by=admin_id)

                released_global = await client.post("/api/ops/emergency-halt/release", headers=admin_headers, json={"scope": "global"})
                assert released_global.status_code == 200, released_global.text
                assert released_global.json()["released_count"] == 1
                released_member = await client.post("/api/ops/emergency-halt/release", headers=admin_headers, json={"scope": "user", "user_id": member_id})
                assert released_member.status_code == 200, released_member.text
                assert released_member.json()["released_count"] == 2
            assert await db.live_halts.count_documents({"active": True, "$or": [{"scope": "global"}, {"user_id": member_id}]}) == 0
        finally:
            await cleanup_route_user(admin_id, admin_email)
            await cleanup_route_user(member_id, member_email)


class SpyLiveAdapter:
    def __init__(self):
        self.calls = []

    async def place_market_buy(self, symbol, notional_usd, client_order_id=None, dry_run=False):
        self.calls.append((symbol, notional_usd, client_order_id, dry_run))
        return {"success": True, "status": "submitted", "symbol": symbol, "side": "BUY", "client_order_id": client_order_id}


SELF_USER = "pre-submit-self-user"


def open_service(monkeypatch, fake_db, adapter):
    monkeypatch.setenv("TRADING_MODE", "live-trading")
    fake_db.bot_configs.docs.append({"user_id": SELF_USER, "live_trading_enabled": True})
    fake_db.live_readonly_reports.docs.append({"user_id": SELF_USER, "checked_at": datetime.now(UTC).isoformat(), "status": "ok"})
    gate = LiveTradingGateV2(LiveTradingGateConfig(live_trading_enabled=True, execution_adapter="coinbase_exchange_v2", signed_approval_required=True))
    return LiveTradingServiceV2(fake_db, adapter=adapter, gate=gate)


async def buy_with_challenge(fake_db, service):
    challenge = await LiveApprovalChallengeServiceV2(fake_db).create_challenge(user_id=SELF_USER, side="BUY", symbol="BTC-USD", notional_usd=10.0)
    return await service.place_market_buy(SELF_USER, "BTC-USD", 10.0, approval_token=challenge["approval_token"], dry_run=False)


@pytest.mark.asyncio
async def test_single_non_dry_run_order_with_fresh_reconciliation_reaches_the_adapter(monkeypatch):
    fake_db = FakeDB()
    adapter = SpyLiveAdapter()
    service = open_service(monkeypatch, fake_db, adapter)

    result = await buy_with_challenge(fake_db, service)

    assert result["status"] == "submitted", result
    assert len(adapter.calls) == 1


@pytest.mark.asyncio
async def test_older_submit_unknown_order_still_blocks_a_new_order(monkeypatch):
    # Room for a second open order, so the pre-submit check is what stops it (the live limits would too).
    monkeypatch.setenv("LIVE_MAX_OPEN_ORDERS", "5")
    fake_db = FakeDB()
    adapter = SpyLiveAdapter()
    service = open_service(monkeypatch, fake_db, adapter)
    states = LiveOrderStateServiceV2(fake_db)
    older = await states.create_order(user_id=SELF_USER, symbol="BTC-USD", side="BUY", notional_usd=5)
    for state in ["gate_checked", "risk_checked", "approved", "submit_unknown"]:
        await states.transition(order_id=older["order_id"], next_state=state, reason="older stuck order")

    result = await buy_with_challenge(fake_db, service)

    assert result["status"] == "pre_submit_blocked", result
    assert "unresolved live order" in result["pre_submit"]["reason"]
    assert adapter.calls == []


@pytest.mark.asyncio
async def test_check_without_exclusion_blocks_any_unresolved_order():
    fake_db = FakeDB()
    await fake_db.live_readonly_reports.insert_one({"user_id": SELF_USER, "checked_at": datetime.now(UTC).isoformat(), "status": "ok"})
    await LiveOrderStateServiceV2(fake_db).create_order(user_id=SELF_USER, symbol="BTC-USD", side="BUY", notional_usd=5)

    with pytest.raises(LivePreSubmitSafetyError, match="unresolved live order"):
        await LivePreSubmitSafetyServiceV2(fake_db).check(SELF_USER)


# M1.5b task 11 (P0-19): the audit chain cannot fork, and verification covers the whole chain.

@pytest.mark.asyncio
async def test_concurrent_audit_appends_build_one_linear_chain():
    await MongoIndexServiceV2(db).ensure_indexes()
    user_id = f"audit-race-{uuid.uuid4().hex}"
    audits = LiveOrderAuditServiceV2(db)
    try:
        await asyncio.gather(*(audits.append({"user_id": user_id, "status": "dry_run", "n": n}) for n in range(20)))

        records = await db.live_order_audits.find({"user_id": user_id}, {"_id": 0}).to_list(100)
        assert len(records) == 20
        assert len({record["previous_hash"] for record in records}) == 20, "two records share a parent: the chain forked"
        report = await audits.verify_user_chain(user_id)
        assert report["status"] == "ok", report["issues"][:5]
        assert report["checked_records"] == 20
        assert sorted(record.get("sequence") or 0 for record in records) == list(range(1, 21))
    finally:
        await db.live_order_audits.delete_many({"user_id": user_id})


@pytest.mark.asyncio
async def test_chain_verification_checks_every_record_and_finds_late_tampering():
    fake_db = FakeDB()
    audits = LiveOrderAuditServiceV2(fake_db)
    for n in range(1200):
        await audits.append({"user_id": "user-long", "status": "dry_run", "n": n})
    assert (await audits.verify_user_chain("user-long"))["status"] == "ok"

    tampered = next(doc for doc in fake_db.live_order_audits.docs if doc["n"] == 1100)
    tampered["status"] = "filled"
    report = await audits.verify_user_chain("user-long")

    assert report["checked_records"] == 1200
    assert report["status"] == "tamper_detected"
    assert {"index": 1100, "type": "payload_hash_mismatch"} in report["issues"]


@pytest.mark.asyncio
async def test_ops_audit_chain_verify_route_checks_the_callers_chain():
    email = f"audit-route-{uuid.uuid4().hex}@example.com"
    user_id = None
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://testserver") as client:
            user_id, headers = await signup(client, email)
            await LiveOrderAuditServiceV2(db).append({"user_id": user_id, "status": "dry_run"})

            unauthenticated = await client.get("/api/ops/audit-chain/verify")
            response = await client.get("/api/ops/audit-chain/verify", headers=headers)

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["user_id"] == user_id
        assert body["status"] == "ok"
        assert body["checked_records"] == 1
        assert unauthenticated.status_code == 401
    finally:
        if user_id:
            await db.live_order_audits.delete_many({"user_id": user_id})
        await cleanup_route_user(user_id, email)
