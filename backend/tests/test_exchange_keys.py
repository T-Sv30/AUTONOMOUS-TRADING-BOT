"""M2 task 7: members connect exchange keys; the server checks, rejects withdraw-capable keys and seals the rest."""

import os
import uuid

os.environ.setdefault("DEBUG", "True")
os.environ.setdefault("JWT_SECRET", "test-secret-for-exchange-key-tests-more-than-32-chars")
os.environ.setdefault("CORS_ORIGINS", "http://localhost:3000")
os.environ.setdefault("MARKET_DATA_SOURCE", "simulated")
os.environ.setdefault("TRADING_MODE", "paper")
os.environ.setdefault("RUNTIME_ROLE", "api")
os.environ.setdefault("API_EMBED_BOT_MANAGER", "false")
os.environ.setdefault("RUN_MONGO_INDEX_BOOTSTRAP", "false")

import logging
import random
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from auth_helpers import signup_member
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pymongo.errors import AutoReconnect, DuplicateKeyError

from api_exchange_key_routes_v2 import get_exchange_credential_service
from app_factory import create_app
from app_state import db
from services.credential_vault_v2 import CredentialSealer
from services.exchange_credential_service_v2 import ExchangeCredentialServiceV2
from services.exchange_key_permissions_v2 import KeyCheckError, KeyPermissions

PASSWORD = "ExchangeKeysPassword123!"
SECRET = "S3CR3T-material-9f8e7d6c5b4a-do-not-leak"
API_KEY = "organizations/org-1/apiKeys/key-abcd1234"


@pytest.fixture(scope="module")
def sealer():
    private = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    pem = private.public_key().public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    return CredentialSealer(pem)


class FakeChecker:
    def __init__(self, permissions: KeyPermissions | None = None, error: Exception | None = None):
        self.permissions = permissions
        self.error = error

    async def check(self, api_key: str, api_secret: str) -> KeyPermissions:
        if self.error:
            raise self.error
        return self.permissions


def assert_secret_not_logged(caplog):
    assert SECRET not in caplog.text
    for record in caplog.records:
        assert SECRET not in "".join(str(value) for value in record.__dict__.values())


class ProxyCollection:
    """Delegates to the real collection; chosen methods are replaced to inject failures."""

    def __init__(self, real, **overrides):
        self._real = real
        self._overrides = overrides

    def __getattr__(self, name):
        return self._overrides.get(name) or getattr(self._real, name)


def db_with(**overrides):
    return SimpleNamespace(exchange_credentials=ProxyCollection(db.exchange_credentials, **overrides))


def view_trade(withdraw: bool = False) -> KeyPermissions:
    return KeyPermissions(can_view=True, can_trade=True, can_withdraw=withdraw, raw=["wallet:accounts:read"], ip_allowlist=["1.2.3.4"])


@asynccontextmanager
async def member_client(sealer, checker):
    app = create_app()
    service = ExchangeCredentialServiceV2(db, sealer, {"coinbase_advanced": checker, "kraken": checker})
    app.dependency_overrides[get_exchange_credential_service] = lambda: service
    ip = f"10.{random.randint(0, 255)}.{random.randint(0, 255)}.{random.randint(1, 254)}"
    transport = httpx.ASGITransport(app=app, client=(ip, 40000), raise_app_exceptions=False)
    email = f"keys-{uuid.uuid4().hex[:10]}@example.com"
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        body = await signup_member(client, email, PASSWORD)
        client.headers["Authorization"] = f"Bearer {body['access_token']}"
        user_id = body["user"]["id"]
        try:
            yield client, user_id
        finally:
            await db.exchange_credentials.delete_many({"user_id": user_id})
            await db.users.delete_many({"id": user_id})


def payload(**overrides):
    return {"exchange": "coinbase_advanced", "api_key": API_KEY, "api_secret": SECRET, **overrides}


@pytest.mark.asyncio
async def test_withdraw_capable_key_is_rejected_and_not_stored(sealer, caplog):
    async with member_client(sealer, FakeChecker(view_trade(withdraw=True))) as (client, user_id):
        with caplog.at_level(logging.DEBUG, logger=None):
            response = await client.post("/api/exchange-keys", json=payload())
        assert_secret_not_logged(caplog)
        assert response.status_code == 400
        assert "withdraw" in response.json()["error"]["message"]
        assert await db.exchange_credentials.count_documents({"user_id": user_id}) == 0


@pytest.mark.asyncio
async def test_permission_check_failure_rejects_the_key(sealer, caplog):
    async with member_client(sealer, FakeChecker(error=KeyCheckError("timeout"))) as (client, user_id):
        with caplog.at_level(logging.DEBUG, logger=None):
            response = await client.post("/api/exchange-keys", json=payload())
        assert_secret_not_logged(caplog)
        assert response.status_code == 400
        assert response.json()["error"]["message"] == "The exchange could not confirm this key's permissions"
        assert SECRET not in response.text
        assert await db.exchange_credentials.count_documents({"user_id": user_id}) == 0


@pytest.mark.asyncio
async def test_unsupported_exchange_is_a_400(sealer):
    async with member_client(sealer, FakeChecker(view_trade())) as (client, _):
        response = await client.post("/api/exchange-keys", json=payload(exchange="binance"))
        assert response.status_code == 400
        assert response.json()["error"]["message"] == "Unsupported exchange"


@pytest.mark.asyncio
async def test_connect_response_shows_only_last_four(sealer):
    async with member_client(sealer, FakeChecker(view_trade())) as (client, user_id):
        response = await client.post("/api/exchange-keys", json=payload(label="main"))
        assert response.status_code == 200, response.text
        listing = await client.get("/api/exchange-keys")
        assert listing.status_code == 200
        for text, body in ((response.text, response.json()), (listing.text, listing.json()["keys"][0])):
            assert body["key_last4"] == "1234"
            assert "sealed" not in body
            assert API_KEY not in text
            assert SECRET not in text
            assert "S3CR3T" not in text
            assert "raw" not in body["permissions"] and "raw" not in body and "ip_allowlist" not in body["permissions"]
            assert body["ip_allowlist"] == ["1.2.3.4"]
        assert response.json()["permissions"]["can_trade"] is True
        stored = await db.exchange_credentials.find_one({"user_id": user_id})
        assert stored["sealed"]["wrapped_key"]
        assert SECRET not in repr(stored) and API_KEY not in repr(stored)


@pytest.mark.asyncio
async def test_secret_never_reaches_logs(sealer, caplog):
    async with member_client(sealer, FakeChecker(view_trade())) as (client, user_id):
        with caplog.at_level(logging.DEBUG, logger=None):
            response = await client.post("/api/exchange-keys", json=payload())
        assert response.status_code == 200
        stored = await db.exchange_credentials.find_one({"user_id": user_id})
        assert SECRET not in repr(stored)
        assert SECRET not in caplog.text
        assert SECRET not in "\n".join(str(record.__dict__) for record in caplog.records)


@pytest.mark.asyncio
async def test_reconnect_replaces_the_previous_key(sealer):
    async with member_client(sealer, FakeChecker(view_trade())) as (client, user_id):
        first = (await client.post("/api/exchange-keys", json=payload())).json()
        second = await client.post("/api/exchange-keys", json=payload(api_key="organizations/org-1/apiKeys/key-wxyz9999"))
        assert second.status_code == 200, second.text
        old = await db.exchange_credentials.find_one({"id": first["id"]})
        assert old["status"] == "replaced" and "sealed" not in old
        active = await db.exchange_credentials.count_documents({"user_id": user_id, "status": "active"})
        assert active == 1
        assert second.json()["key_last4"] == "9999"


@pytest.mark.asyncio
async def test_member_cannot_delete_another_members_key(sealer):
    async with member_client(sealer, FakeChecker(view_trade())) as (owner, owner_id):
        created = (await owner.post("/api/exchange-keys", json=payload())).json()
        async with member_client(sealer, FakeChecker(view_trade())) as (other, _):
            response = await other.delete(f"/api/exchange-keys/{created['id']}")
            assert response.status_code == 404
            assert response.json()["error"]["message"] == "Key not found"
            assert (await other.delete(f"/api/exchange-keys/{uuid.uuid4()}")).status_code == 404
        record = await db.exchange_credentials.find_one({"id": created["id"]})
        assert record["status"] == "active" and "sealed" in record
        deleted = await owner.delete(f"/api/exchange-keys/{created['id']}")
        assert deleted.status_code == 200
        record = await db.exchange_credentials.find_one({"id": created["id"]})
        assert record["status"] == "deleted" and "sealed" not in record and record["deleted_at"]
        assert (await owner.get("/api/exchange-keys")).json()["keys"] == []
        assert (await owner.delete(f"/api/exchange-keys/{created['id']}")).status_code == 404


@pytest.mark.asyncio
async def test_connect_without_vault_config_returns_503(sealer):
    async with member_client(None, FakeChecker(view_trade())) as (client, user_id):
        response = await client.post("/api/exchange-keys", json=payload())
        assert response.status_code == 503
        assert response.json()["error"]["message"] == "Key storage is not configured"
        assert await db.exchange_credentials.count_documents({"user_id": user_id}) == 0


@pytest.mark.asyncio
async def test_validation_errors_never_echo_the_secret(sealer):
    async with member_client(sealer, FakeChecker(view_trade())) as (client, _):
        missing_exchange = await client.post("/api/exchange-keys", json={"api_key": API_KEY, "api_secret": SECRET})
        assert missing_exchange.status_code == 422
        assert SECRET not in missing_exchange.text and "S3CR3T" not in missing_exchange.text
        oversized = "Z" * 5000
        too_long = await client.post("/api/exchange-keys", json=payload(api_secret=oversized))
        assert too_long.status_code == 422
        assert "ZZZZZZZZ" not in too_long.text
        bad_key = await client.post("/api/exchange-keys", json=payload(api_key="K" * 5000))
        assert bad_key.status_code == 422
        assert "KKKKKKKK" not in bad_key.text


@pytest.mark.asyncio
async def test_exchange_keys_require_authentication(sealer):
    transport = httpx.ASGITransport(app=create_app(), client=("10.9.9.9", 40000))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        assert (await client.get("/api/exchange-keys")).status_code in (401, 403)


@pytest.mark.asyncio
async def test_failed_insert_keeps_the_previous_key_active(sealer):
    async with member_client(sealer, FakeChecker(view_trade())) as (client, user_id):
        first = (await client.post("/api/exchange-keys", json=payload())).json()

        async def broken_insert(*args, **kwargs):
            raise AutoReconnect("network down")

        app = create_app()
        service = ExchangeCredentialServiceV2(db_with(insert_one=broken_insert), sealer, {"coinbase_advanced": FakeChecker(view_trade())})
        app.dependency_overrides[get_exchange_credential_service] = lambda: service
        transport = httpx.ASGITransport(app=app, client=("10.7.7.7", 40000), raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver", headers=client.headers) as failing:
            response = await failing.post("/api/exchange-keys", json=payload(api_key="organizations/org-1/apiKeys/key-wxyz9999"))
        assert response.status_code == 500
        old = await db.exchange_credentials.find_one({"id": first["id"]})
        assert old["status"] == "active" and old["sealed"]["wrapped_key"]
        assert await db.exchange_credentials.count_documents({"user_id": user_id}) == 1


@pytest.mark.asyncio
async def test_duplicate_at_promote_returns_409_and_leaves_one_active(sealer):
    async with member_client(sealer, FakeChecker(view_trade())) as (client, user_id):
        await client.post("/api/exchange-keys", json=payload())
        competitor_id = str(uuid.uuid4())

        async def losing_promote(*args, **kwargs):
            # A concurrent connect wins the unique slot just before this promote.
            await db.exchange_credentials.insert_one(
                {"id": competitor_id, "user_id": user_id, "exchange": "coinbase_advanced", "key_last4": "0000", "status": "active", "created_at": "x", "permissions": {}}
            )
            raise DuplicateKeyError("E11000 duplicate key")

        app = create_app()
        service = ExchangeCredentialServiceV2(db_with(update_one=losing_promote), sealer, {"coinbase_advanced": FakeChecker(view_trade())})
        app.dependency_overrides[get_exchange_credential_service] = lambda: service
        transport = httpx.ASGITransport(app=app, client=("10.7.7.8", 40000), raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver", headers=client.headers) as racing:
            response = await racing.post("/api/exchange-keys", json=payload(api_key="organizations/org-1/apiKeys/key-wxyz9999"))
        assert response.status_code == 409
        assert response.json()["error"]["message"] == "Another key connection for this exchange is in progress"
        assert await db.exchange_credentials.count_documents({"user_id": user_id, "status": "active"}) == 1
        assert await db.exchange_credentials.count_documents({"user_id": user_id, "status": "pending"}) == 0
        assert (await db.exchange_credentials.find_one({"user_id": user_id, "status": "active"}))["id"] == competitor_id


@pytest.mark.asyncio
async def test_failed_promote_restores_the_previous_key(sealer):
    async with member_client(sealer, FakeChecker(view_trade())) as (client, user_id):
        first = (await client.post("/api/exchange-keys", json=payload())).json()

        async def broken_promote(*args, **kwargs):
            raise AutoReconnect("network down")

        app = create_app()
        service = ExchangeCredentialServiceV2(db_with(update_one=broken_promote), sealer, {"coinbase_advanced": FakeChecker(view_trade())})
        app.dependency_overrides[get_exchange_credential_service] = lambda: service
        transport = httpx.ASGITransport(app=app, client=("10.7.7.9", 40000), raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver", headers=client.headers) as failing:
            response = await failing.post("/api/exchange-keys", json=payload(api_key="organizations/org-1/apiKeys/key-wxyz9999"))
        assert response.status_code == 500
        old = await db.exchange_credentials.find_one({"id": first["id"]})
        assert old["status"] == "active" and old["sealed"]["wrapped_key"] and "replaced_by" not in old
        assert await db.exchange_credentials.count_documents({"user_id": user_id, "status": "pending"}) == 0
        assert await db.exchange_credentials.count_documents({"user_id": user_id}) == 1
