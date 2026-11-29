"""M2 task 2: signup needs an invite and accepted terms; admins manage invites."""

import os
import uuid

os.environ.setdefault("DEBUG", "True")
os.environ.setdefault("JWT_SECRET", "test-secret-for-invite-tests-more-than-32-chars")
os.environ.setdefault("CORS_ORIGINS", "http://localhost:3000")
os.environ.setdefault("MARKET_DATA_SOURCE", "simulated")
os.environ.setdefault("TRADING_MODE", "paper")
os.environ.setdefault("RUNTIME_ROLE", "api")
os.environ.setdefault("API_EMBED_BOT_MANAGER", "false")
os.environ.setdefault("RUN_MONGO_INDEX_BOOTSTRAP", "false")

import random
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fakes import FakeDB
from pymongo.errors import DuplicateKeyError

import auth_core
from app_factory import create_app
from app_state import db

PASSWORD = "InviteTestPassword123!"
GENERIC = "Could not create account"


def random_ip() -> str:
    return f"10.{random.randint(0, 255)}.{random.randint(0, 255)}.{random.randint(1, 254)}"


def invite_service():
    # Imported lazily so a missing module fails the test that needs it, not the whole file.
    from services.invite_service_v2 import InviteServiceV2

    return InviteServiceV2(db)


@asynccontextmanager
async def client_from(ip: str | None = None):
    transport = httpx.ASGITransport(app=create_app(), client=(ip or random_ip(), 40000))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


async def seed_user(roles: list[str] | None = None) -> tuple[dict, dict]:
    """Insert a user straight into Mongo (so the deployment is no longer fresh) and return it with auth headers."""
    user_id = str(uuid.uuid4())
    user = {
        "id": user_id,
        "email": f"seed-{uuid.uuid4().hex}@example.com",
        "password_hash": "x",
        "created_at": datetime.now(UTC).isoformat(),
        "token_version": 0,
        "status": "active",
    }
    if roles:
        user["roles"] = roles
    await db.users.insert_one(dict(user))
    return user, {"Authorization": f"Bearer {auth_core.token_for(user)}"}


def new_email() -> str:
    return f"invitee-{uuid.uuid4().hex}@example.com"


def signup_body(email: str, code: str | None, accept_terms: bool = True) -> dict:
    body = {"email": email, "password": PASSWORD, "accept_terms": accept_terms}
    if code is not None:
        body["invite_code"] = code
    return body


async def cleanup(emails: list[str], user_ids: list[str], invite_ids: list[str] | None = None) -> None:
    for email in emails:
        await db.users.delete_many({"email": email})
        await db.auth_failures.delete_many({"email": email})
    for user_id in user_ids:
        await db.users.delete_many({"id": user_id})
        for collection_name in ["bot_configs", "portfolio_state", "alerts"]:
            await getattr(db, collection_name).delete_many({"user_id": user_id})
    for invite_id in invite_ids or []:
        await db.invites.delete_many({"id": invite_id})


@pytest.mark.asyncio
async def test_signup_without_invite_is_refused_once_users_exist():
    seeded, _ = await seed_user()
    email = new_email()
    try:
        async with client_from() as client:
            response = await client.post("/api/auth/signup", json=signup_body(email, None))
        assert response.status_code == 400, response.text
        assert response.json()["error"]["message"] == GENERIC
        assert await db.users.find_one({"email": email}) is None
    finally:
        await cleanup([email], [seeded["id"]])


@pytest.mark.asyncio
async def test_invite_is_single_use():
    seeded, _ = await seed_user()
    first, second = new_email(), new_email()
    user_ids, invite_ids = [], []
    try:
        code, invite = await invite_service().create(seeded["id"])
        invite_ids.append(invite["id"])
        async with client_from() as client:
            ok = await client.post("/api/auth/signup", json=signup_body(first, code))
            assert ok.status_code == 200, ok.text
            user_ids.append(ok.json()["user"]["id"])
            again = await client.post("/api/auth/signup", json=signup_body(second, code))
        assert again.status_code == 400, again.text
        assert again.json()["error"]["message"] == GENERIC
        stored = await db.invites.find_one({"id": invite["id"]})
        assert stored["used_at"] is not None
        assert stored["used_by"] == user_ids[0]
    finally:
        await cleanup([first, second], user_ids, invite_ids)


@pytest.mark.asyncio
async def test_expired_and_revoked_invites_are_refused():
    seeded, _ = await seed_user()
    emails = [new_email(), new_email()]
    invite_ids = []
    try:
        service = invite_service()
        expired_code, expired = await service.create(seeded["id"])
        revoked_code, revoked = await service.create(seeded["id"])
        invite_ids += [expired["id"], revoked["id"]]
        past = datetime.now(UTC) - timedelta(days=1)
        await db.invites.update_one({"id": expired["id"]}, {"$set": {"expires_at": past, "expires_at_ts": past}})
        assert await service.revoke(revoked["id"]) is True
        async with client_from() as client:
            for email, code in zip(emails, [expired_code, revoked_code], strict=True):
                response = await client.post("/api/auth/signup", json=signup_body(email, code))
                assert response.status_code == 400, response.text
                assert response.json()["error"]["message"] == GENERIC
        assert await db.users.count_documents({"email": {"$in": emails}}) == 0
    finally:
        await cleanup(emails, [seeded["id"]], invite_ids)


@pytest.mark.asyncio
async def test_invite_bound_to_email_refuses_other_emails():
    seeded, _ = await seed_user()
    bound, other = new_email(), new_email()
    user_ids, invite_ids = [], []
    try:
        code, invite = await invite_service().create(seeded["id"], email=bound)
        invite_ids.append(invite["id"])
        async with client_from() as client:
            refused = await client.post("/api/auth/signup", json=signup_body(other, code))
            assert refused.status_code == 400, refused.text
            assert (await db.invites.find_one({"id": invite["id"]}))["used_at"] is None
            ok = await client.post("/api/auth/signup", json=signup_body(bound, code))
            assert ok.status_code == 200, ok.text
            user_ids.append(ok.json()["user"]["id"])
    finally:
        await cleanup([bound, other], user_ids, invite_ids)


class FailingInsertUsers:
    """Users collection whose insert_one loses a unique-key race after the invite was claimed."""

    def __init__(self, users):
        self._users = users

    async def insert_one(self, doc):
        raise DuplicateKeyError("E11000 duplicate key error: simulated race")

    def __getattr__(self, name):
        return getattr(self._users, name)


class FailingInsertDB:
    def __init__(self, real_db):
        self._db = real_db
        self.users = FailingInsertUsers(real_db.users)

    def __getattr__(self, name):
        return getattr(self._db, name)


@pytest.mark.asyncio
async def test_failed_user_insert_releases_the_invite(monkeypatch):
    seeded, _ = await seed_user()
    email = new_email()
    invite_ids = []
    try:
        code, invite = await invite_service().create(seeded["id"])
        invite_ids.append(invite["id"])
        monkeypatch.setattr(auth_core, "db", FailingInsertDB(db))
        async with client_from() as client:
            response = await client.post("/api/auth/signup", json=signup_body(email, code))
        assert response.status_code == 400, response.text
        assert response.json()["error"]["message"] == GENERIC
        stored = await db.invites.find_one({"id": invite["id"]})
        assert stored["used_at"] is None
        assert stored["used_by"] is None
    finally:
        monkeypatch.undo()
        await cleanup([email], [seeded["id"]], invite_ids)


@pytest.mark.asyncio
async def test_duplicate_email_does_not_burn_the_invite():
    seeded, _ = await seed_user()
    invite_ids = []
    try:
        code, invite = await invite_service().create(seeded["id"])
        invite_ids.append(invite["id"])
        async with client_from() as client:
            response = await client.post("/api/auth/signup", json=signup_body(seeded["email"], code))
        assert response.status_code == 400, response.text
        assert (await db.invites.find_one({"id": invite["id"]}))["used_at"] is None
    finally:
        await cleanup([], [seeded["id"]], invite_ids)


async def test_failed_insert_after_first_admin_claim_releases_the_bootstrap(monkeypatch):
    fake = FakeDB()
    fake.users.add_unique("email")
    monkeypatch.setattr(auth_core, "db", fake)
    monkeypatch.setattr(auth_core, "OPS_ADMIN_EMAILS", set())

    async def losing_insert(doc):
        raise DuplicateKeyError("E11000 duplicate key error: simulated race")

    monkeypatch.setattr(fake.users, "insert_one", losing_insert)
    with pytest.raises(auth_core.HTTPException) as caught:
        await auth_core.signup(auth_core.UserCreate(email="first@x.io", password=PASSWORD, accept_terms=True), "1.2.3.4")
    assert caught.value.status_code == 400
    assert caught.value.detail == GENERIC
    # The claim is gone, so the next signup on a fresh deployment can still become the admin.
    assert fake.system_flags.docs == []


async def test_losing_the_first_admin_claim_is_refused(monkeypatch):
    fake = FakeDB()
    await fake.system_flags.insert_one({"_id": "admin_bootstrap", "user_id": "someone-else"})
    monkeypatch.setattr(auth_core, "db", fake)
    monkeypatch.setattr(auth_core, "OPS_ADMIN_EMAILS", set())
    with pytest.raises(auth_core.HTTPException) as caught:
        await auth_core.signup(auth_core.UserCreate(email="late@x.io", password=PASSWORD, accept_terms=True), "1.2.3.4")
    assert caught.value.status_code == 400
    assert caught.value.detail == GENERIC
    assert fake.users.docs == []


@pytest.mark.asyncio
async def test_terms_must_be_accepted():
    seeded, _ = await seed_user()
    email = new_email()
    user_ids, invite_ids = [], []
    try:
        code, invite = await invite_service().create(seeded["id"])
        invite_ids.append(invite["id"])
        async with client_from() as client:
            refused = await client.post("/api/auth/signup", json=signup_body(email, code, accept_terms=False))
            assert refused.status_code == 400, refused.text
            assert refused.json()["error"]["message"] == GENERIC
            assert (await db.invites.find_one({"id": invite["id"]}))["used_at"] is None
            ok = await client.post("/api/auth/signup", json=signup_body(email, code))
            assert ok.status_code == 200, ok.text
            user_ids.append(ok.json()["user"]["id"])
        stored = await db.users.find_one({"email": email})
        assert stored["terms_version"] == "2026-11-28"
        assert stored["terms_accepted_at"]
        assert stored["status"] == "active"
        assert stored["invited_by"] == seeded["id"]
    finally:
        await cleanup([email], user_ids + [seeded["id"]], invite_ids)


@pytest.mark.asyncio
async def test_member_cannot_create_invites():
    member, headers = await seed_user(["member"])
    try:
        async with client_from() as client:
            created = await client.post("/api/admin/invites", headers=headers, json={"expires_in_days": 7})
            listed = await client.get("/api/admin/invites", headers=headers)
        assert created.status_code == 403, created.text
        assert listed.status_code == 403, listed.text
        assert await db.invites.count_documents({"created_by": member["id"]}) == 0
    finally:
        await cleanup([], [member["id"]])


@pytest.mark.asyncio
async def test_admin_creates_lists_and_revokes_invites():
    admin, headers = await seed_user(["admin"])
    invite_ids = []
    try:
        async with client_from() as client:
            created = await client.post("/api/admin/invites", headers=headers, json={"expires_in_days": 3})
            assert created.status_code == 200, created.text
            code, invite = created.json()["code"], created.json()["invite"]
            invite_ids.append(invite["id"])
            assert len(code) >= 20
            assert "code_hash" not in invite

            bad = await client.post("/api/admin/invites", headers=headers, json={"expires_in_days": 31})
            assert bad.status_code == 422

            revoked = await client.post(f"/api/admin/invites/{invite['id']}/revoke", headers=headers)
            assert revoked.status_code == 200, revoked.text
            missing = await client.post("/api/admin/invites/does-not-exist/revoke", headers=headers)
            assert missing.status_code == 404
        assert (await db.invites.find_one({"id": invite["id"]}))["revoked"] is True
    finally:
        await cleanup([], [admin["id"]], invite_ids)
        await db.admin_audit.delete_many({"admin_id": admin["id"]})


@pytest.mark.asyncio
async def test_invite_create_and_revoke_are_audited_without_the_code():
    admin, headers = await seed_user(["admin"])
    invite_ids = []
    try:
        async with client_from() as client:
            created = await client.post("/api/admin/invites", headers=headers, json={"expires_in_days": 3, "email": "Bound@Example.com"})
            assert created.status_code == 200, created.text
            code, invite = created.json()["code"], created.json()["invite"]
            invite_ids.append(invite["id"])
            revoked = await client.post(f"/api/admin/invites/{invite['id']}/revoke", headers=headers)
            assert revoked.status_code == 200, revoked.text
            missing = await client.post("/api/admin/invites/does-not-exist/revoke", headers=headers)
            assert missing.status_code == 404

        rows = await db.admin_audit.find({"admin_id": admin["id"]}, {"_id": 0}).sort("at", 1).to_list(None)
        assert [row["action"] for row in rows] == ["invite_create", "invite_revoke"]
        create_row, revoke_row = rows
        # Same shape as the member admin rows.
        for row in rows:
            assert set(row) == {"id", "admin_id", "action", "target_user_id", "details", "at"}
            assert row["target_user_id"] is None
        assert create_row["details"]["invite_id"] == invite["id"]
        assert create_row["details"]["email"] == "bound@example.com"
        assert create_row["details"]["expires_at"]
        assert revoke_row["details"] == {"invite_id": invite["id"]}
        stored_hash = (await db.invites.find_one({"id": invite["id"]}))["code_hash"]
        for row in rows:
            assert code not in repr(row)
            assert stored_hash not in repr(row)
    finally:
        await cleanup([], [admin["id"]], invite_ids)
        await db.admin_audit.delete_many({"admin_id": admin["id"]})


@pytest.mark.asyncio
async def test_invite_list_never_returns_code_hash():
    admin, headers = await seed_user(["admin"])
    invite_ids = []
    try:
        code, invite = await invite_service().create(admin["id"])
        invite_ids.append(invite["id"])
        async with client_from() as client:
            response = await client.get("/api/admin/invites?limit=500", headers=headers)
            too_many = await client.get("/api/admin/invites?limit=501", headers=headers)
        assert response.status_code == 200, response.text
        invites = response.json()["invites"]
        assert any(item["id"] == invite["id"] for item in invites)
        assert all("code_hash" not in item and "_id" not in item for item in invites)
        assert code not in response.text
        assert too_many.status_code == 422
    finally:
        await cleanup([], [admin["id"]], invite_ids)
