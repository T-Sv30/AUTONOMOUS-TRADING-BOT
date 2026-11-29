"""Follow-up to M2: trusted proxy resolution, the per-route rate limiter, and readiness that observes both."""

import os

os.environ.setdefault("DEBUG", "True")
os.environ.setdefault("JWT_SECRET", "test-secret-for-rate-limit-tests-more-than-32-chars")
os.environ.setdefault("CORS_ORIGINS", "http://localhost:3000")
os.environ.setdefault("MARKET_DATA_SOURCE", "simulated")
os.environ.setdefault("TRADING_MODE", "paper")
os.environ.setdefault("RUNTIME_ROLE", "api")
os.environ.setdefault("API_EMBED_BOT_MANAGER", "false")
os.environ.setdefault("RUN_MONGO_INDEX_BOOTSTRAP", "false")

import random
import time
import uuid

import httpx
import pytest
from auth_helpers import signup_admin, signup_member
from fakes import FakeDB
from fastapi import FastAPI
from pydantic import ValidationError

from app_factory import create_app, readiness_failures
from app_state import db
from services import client_ip_v2
from services.client_ip_v2 import parse_trusted_proxies, proxy_resolution_ok, resolve_client_ip
from services.phase14_operations_hardening_service_v2 import Phase14OperationsHardeningServiceV2
from services.rate_limit_v2 import RULES, RateLimitRule, app_has_rate_limiter, hit
from services.settings_v2 import SettingsV2

PASSWORD = "RateLimitPassword123!"
PROXIES = parse_trusted_proxies(["100.64.0.0/10", "10.0.0.5"])


@pytest.fixture(autouse=True)
def fresh_observations():
    client_ip_v2.reset_observations()
    yield
    client_ip_v2.reset_observations()


def random_ip() -> str:
    return f"10.{random.randint(0, 255)}.{random.randint(0, 255)}.{random.randint(1, 254)}"


# Resolution


def test_untrusted_peer_is_the_client_and_its_header_is_ignored():
    assert resolve_client_ip("203.0.113.9", "1.1.1.1", PROXIES) == "203.0.113.9"


def test_trusted_proxy_yields_the_rightmost_untrusted_hop():
    # The client sent a fake leftmost hop; the proxy appended the real address on the right.
    assert resolve_client_ip("100.64.3.2", "6.6.6.6, 198.51.100.7", PROXIES) == "198.51.100.7"


def test_chained_trusted_proxies_are_skipped():
    assert resolve_client_ip("100.64.3.2", "198.51.100.7, 10.0.0.5", PROXIES) == "198.51.100.7"


def test_trusted_proxy_without_header_falls_back_to_peer():
    assert resolve_client_ip("100.64.3.2", None, PROXIES) == "100.64.3.2"


def test_no_trusted_proxies_means_the_header_is_never_believed():
    assert resolve_client_ip("100.64.3.2", "198.51.100.7", ()) == "100.64.3.2"


def test_bad_trusted_proxy_entry_fails_settings():
    with pytest.raises(ValidationError) as excinfo:
        SettingsV2(debug=True, jwt_secret="debug", cors_origins=["http://localhost:3000"], trusted_proxy_ips=["not-an-ip"])
    assert "TRUSTED_PROXY_IPS" in str(excinfo.value)


def test_forwarded_request_from_untrusted_peer_fails_proxy_resolution_for_a_while():
    assert proxy_resolution_ok()
    resolve_client_ip("100.64.3.2", "198.51.100.7", ())
    assert not proxy_resolution_ok()
    later = time.monotonic() + client_ip_v2.UNTRUSTED_FORWARD_WINDOW_SECONDS + 1
    assert proxy_resolution_ok(now=later)


# Readiness observes what is running


@pytest.mark.asyncio
async def test_strict_readiness_fails_when_the_rate_limiter_is_not_installed():
    assert "rate_limiter" in await readiness_failures(True, FastAPI())
    app = create_app()
    assert app_has_rate_limiter(app)
    assert "rate_limiter" not in await readiness_failures(True, app)


@pytest.mark.asyncio
async def test_strict_readyz_fails_when_a_proxy_is_not_trusted():
    transport = httpx.ASGITransport(app=create_app(), client=("100.64.3.2", 40000))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/readyz?strict=true", headers={"X-Forwarded-For": "198.51.100.7"})
    assert response.status_code == 503
    assert "client_ip_resolution" in response.json()["failed_checks"]


@pytest.mark.asyncio
async def test_phase14_ignores_a_claimed_rate_limit_flag(monkeypatch):
    import services.rate_limit_v2 as rate_limit

    def service():
        # The class has no constructor; evaluate() reads self.db, so set it the way a caller would.
        instance = Phase14OperationsHardeningServiceV2()
        instance.db = FakeDB()
        return instance

    monkeypatch.setattr(rate_limit, "_instances", 0)
    claimed = {"rate_limiting_enabled": True}
    result = await service().evaluate("u1", claimed)
    assert "rate_limiting_enabled" in {item["name"] for item in result["blockers"]}

    monkeypatch.setattr(rate_limit, "_instances", 1)
    result = await service().evaluate("u1", {"rate_limiting_enabled": False})
    assert "rate_limiting_enabled" not in {item["name"] for item in result["blockers"]}


# Counting


@pytest.mark.asyncio
async def test_hit_counts_within_a_window_and_resets_after_it():
    fake = FakeDB()
    rule = RateLimitRule("t", "POST", "/x", per="ip", limit=2, window_seconds=60)
    start = 1_800_000_000 - (1_800_000_000 % 60)
    assert (await hit(fake, rule, "ip:a", now=start + 1))[0] == 1
    count, retry_after = await hit(fake, rule, "ip:a", now=start + 30)
    assert count == 2 and retry_after == 30
    assert (await hit(fake, rule, "ip:b", now=start + 30))[0] == 1
    assert (await hit(fake, rule, "ip:a", now=start + 61))[0] == 1


@pytest.mark.asyncio
async def test_key_connect_is_limited_per_user():
    connect_rule = next(rule for rule in RULES if rule.name == "exchange_key_connect")
    app = create_app()
    transport = httpx.ASGITransport(app=app, client=(random_ip(), 40000), raise_app_exceptions=False)
    users = []
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            first = await signup_member(client, f"rl-{uuid.uuid4().hex[:10]}@example.com", PASSWORD)
            second = await signup_member(client, f"rl-{uuid.uuid4().hex[:10]}@example.com", PASSWORD)
            users = [first["user"]["id"], second["user"]["id"]]
            # An unsupported exchange is refused before any exchange call, so these attempts are cheap.
            body = {"exchange": "binance", "api_key": "k", "api_secret": "s"}
            headers = {"Authorization": f"Bearer {first['access_token']}"}
            for _ in range(connect_rule.limit):
                assert (await client.post("/api/exchange-keys", json=body, headers=headers)).status_code == 400
            limited = await client.post("/api/exchange-keys", json=body, headers=headers)
            assert limited.status_code == 429, limited.text
            assert int(limited.headers["Retry-After"]) >= 1
            assert limited.json()["error"]["code"] == "RATE_LIMITED"
            # Another member on the same IP has their own budget.
            other = await client.post("/api/exchange-keys", json=body, headers={"Authorization": f"Bearer {second['access_token']}"})
            assert other.status_code == 400, other.text
    finally:
        for user_id in users:
            await db.rate_limits.delete_many({"_id": {"$regex": f"^exchange_key_connect\\|user:{user_id}\\|"}})
            await db.users.delete_many({"id": user_id})
            await db.bot_configs.delete_many({"user_id": user_id})
            await db.refresh_tokens.delete_many({"user_id": user_id})


@pytest.mark.asyncio
async def test_admin_can_see_how_their_ip_resolved(monkeypatch):
    from services.settings_v2 import SETTINGS

    monkeypatch.setattr(SETTINGS, "trusted_proxy_ips", ["100.64.0.0/10"])
    transport = httpx.ASGITransport(app=create_app(), client=("100.64.9.9", 40000))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        admin = await signup_admin(client, f"rl-admin-{uuid.uuid4().hex[:10]}@example.com", PASSWORD)
        try:
            response = await client.get(
                "/api/admin/client-ip",
                headers={"Authorization": f"Bearer {admin['access_token']}", "X-Forwarded-For": "6.6.6.6, 198.51.100.7"},
            )
            assert response.status_code == 200, response.text
            data = response.json()
            assert data["peer"] == "100.64.9.9"
            assert data["resolved"] == "198.51.100.7"
            assert data["proxy_resolution_ok"] is True
        finally:
            await db.users.delete_many({"id": admin["user"]["id"]})
            await db.bot_configs.delete_many({"user_id": admin["user"]["id"]})
            await db.refresh_tokens.delete_many({"user_id": admin["user"]["id"]})
            await db.auth_failures.delete_many({"email": admin["user"]["email"]})
