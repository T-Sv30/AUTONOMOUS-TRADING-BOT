"""M2 task 9: short access tokens, rotating refresh cookies, reuse revokes every session."""

import os

os.environ.setdefault("DEBUG", "True")
os.environ.setdefault("JWT_SECRET", "test-secret-for-refresh-token-tests-more-than-32-chars")
os.environ.setdefault("CORS_ORIGINS", "http://localhost:3000")
os.environ.setdefault("MARKET_DATA_SOURCE", "simulated")
os.environ.setdefault("TRADING_MODE", "paper")
os.environ.setdefault("RUNTIME_ROLE", "api")
os.environ.setdefault("API_EMBED_BOT_MANAGER", "false")
os.environ.setdefault("RUN_MONGO_INDEX_BOOTSTRAP", "false")

import random
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
from auth_helpers import signup_admin, signup_member

from app_factory import create_app
from app_state import db

PASSWORD = "RefreshTokenPassword123!"
COOKIE = "refresh_token"


def random_ip() -> str:
    return f"10.{random.randint(0, 255)}.{random.randint(0, 255)}.{random.randint(1, 254)}"


@asynccontextmanager
async def client_from():
    transport = httpx.ASGITransport(app=create_app(), client=(random_ip(), 40000))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


def new_email() -> str:
    return f"refresh-{uuid.uuid4().hex}@example.com"


def bearer(body: dict) -> dict:
    return {"Authorization": f"Bearer {body['access_token']}"}


def with_cookie(value: str) -> dict:
    # An explicit Cookie header replaces whatever the client's jar would send.
    return {"Cookie": f"{COOKIE}={value}"}


async def age_use_past_grace(token: str) -> None:
    """Move a used token's use outside the reuse grace window, so a replay counts as theft."""
    from services.refresh_token_service_v2 import REUSE_GRACE_SECONDS, hash_token

    used_at = (datetime.now(UTC) - timedelta(seconds=REUSE_GRACE_SECONDS + 5)).isoformat()
    result = await db.refresh_tokens.update_one({"token_hash": hash_token(token)}, {"$set": {"used_at": used_at}})
    assert result.matched_count == 1


async def cleanup(*users: dict) -> None:
    for user in users:
        await db.users.delete_many({"id": user["id"]})
        await db.auth_failures.delete_many({"email": user["email"]})
        await db.bot_configs.delete_many({"user_id": user["id"]})
        await db.refresh_tokens.delete_many({"user_id": user["id"]})


@pytest.mark.asyncio
async def test_access_token_lasts_15_minutes():
    async with client_from() as client:
        body = await signup_member(client, new_email(), PASSWORD)
        try:
            claims = jwt.decode(body["access_token"], options={"verify_signature": False})
            expected = datetime.now(UTC) + timedelta(minutes=15)
            assert abs(claims["exp"] - expected.timestamp()) < 120
        finally:
            await cleanup(body["user"])


@pytest.mark.asyncio
async def test_refresh_rotates_and_old_token_stops_working():
    async with client_from() as client:
        body = await signup_member(client, new_email(), PASSWORD)
        try:
            first = client.cookies.get(COOKIE)
            assert first and first.startswith("rt_") and len(first) == 51
            refreshed = await client.post("/api/auth/refresh")
            assert refreshed.status_code == 200, refreshed.text
            data = refreshed.json()
            assert data["user"]["id"] == body["user"]["id"]
            assert (await client.get("/api/bot-config", headers=bearer(data))).status_code == 200
            second = client.cookies.get(COOKIE)
            assert second and second != first
            stored = await db.refresh_tokens.find_one({"user_id": body["user"]["id"], "token_hash": {"$exists": True}})
            assert stored and "token" not in stored and first not in stored.values()
            replay = await client.post("/api/auth/refresh", headers=with_cookie(first))
            assert replay.status_code == 401, replay.text
        finally:
            await cleanup(body["user"])


@pytest.mark.asyncio
async def test_reused_refresh_token_revokes_every_session():
    async with client_from() as client:
        body = await signup_member(client, new_email(), PASSWORD)
        try:
            token_a = client.cookies.get(COOKIE)
            assert token_a
            refreshed = await client.post("/api/auth/refresh")
            assert refreshed.status_code == 200, refreshed.text
            token_b = client.cookies.get(COOKIE)
            fresh_access = bearer(refreshed.json())
            assert (await client.get("/api/bot-config", headers=fresh_access)).status_code == 200

            await age_use_past_grace(token_a)
            reuse = await client.post("/api/auth/refresh", headers=with_cookie(token_a))
            assert reuse.status_code == 401, reuse.text
            # The family is dead: the newest token and every access token issued so far stop working.
            owner = await client.post("/api/auth/refresh", headers=with_cookie(token_b))
            assert owner.status_code == 401, owner.text
            assert (await client.get("/api/bot-config", headers=bearer(body))).status_code == 401
            assert (await client.get("/api/bot-config", headers=fresh_access)).status_code == 401
        finally:
            await cleanup(body["user"])


@pytest.mark.asyncio
async def test_reuse_within_grace_is_refused_without_revoking_sessions():
    """A second tab or a lost response replays the token at once: it gets 401, and the new session lives on."""
    async with client_from() as client:
        body = await signup_member(client, new_email(), PASSWORD)
        try:
            token_a = client.cookies.get(COOKIE)
            refreshed = await client.post("/api/auth/refresh")
            assert refreshed.status_code == 200, refreshed.text
            token_b = client.cookies.get(COOKIE)
            fresh_access = bearer(refreshed.json())

            replay = await client.post("/api/auth/refresh", headers=with_cookie(token_a))
            assert replay.status_code == 401, replay.text
            assert "access_token" not in replay.text
            # Nothing was revoked: the newest refresh token and the fresh access token still work.
            assert (await client.get("/api/bot-config", headers=fresh_access)).status_code == 200
            owner = await client.post("/api/auth/refresh", headers=with_cookie(token_b))
            assert owner.status_code == 200, owner.text
        finally:
            await cleanup(body["user"])


@pytest.mark.asyncio
async def test_cookie_flags():
    async with client_from() as client:
        body = await signup_member(client, new_email(), PASSWORD)
        try:
            login = await client.post("/api/auth/login", json={"email": body["user"]["email"], "password": PASSWORD})
            assert login.status_code == 200, login.text
            header = login.headers.get("set-cookie", "")
            assert header.startswith(f"{COOKIE}=rt_"), header
            lowered = header.lower()
            assert "httponly" in lowered
            assert "samesite=strict" in lowered
            assert "path=/api/auth" in lowered
            assert f"max-age={14 * 86400}" in lowered
        finally:
            await cleanup(body["user"])


@pytest.mark.asyncio
async def test_logout_clears_cookie_and_kills_the_token():
    async with client_from() as client:
        body = await signup_member(client, new_email(), PASSWORD)
        try:
            token = client.cookies.get(COOKIE)
            assert token
            out = await client.post("/api/auth/logout")
            assert out.status_code == 200, out.text
            assert COOKIE in out.headers.get("set-cookie", "")
            assert (await client.post("/api/auth/refresh", headers=with_cookie(token))).status_code == 401
            # No or unknown cookie still answers 200.
            again = await client.post("/api/auth/logout", headers=with_cookie("rt_unknown"))
            assert again.status_code == 200, again.text
        finally:
            await cleanup(body["user"])


@pytest.mark.asyncio
async def test_logout_all_revokes_refresh_tokens():
    async with client_from() as client:
        body = await signup_member(client, new_email(), PASSWORD)
        try:
            token = client.cookies.get(COOKIE)
            assert token
            out = await client.post("/api/auth/logout-all", headers=bearer(body))
            assert out.status_code == 200, out.text
            refreshed = await client.post("/api/auth/refresh", headers=with_cookie(token))
            assert refreshed.status_code == 401, refreshed.text
        finally:
            await cleanup(body["user"])


@pytest.mark.asyncio
async def test_suspended_user_cannot_refresh():
    async with client_from() as client:
        admin = await signup_admin(client, new_email(), PASSWORD)
        member = await signup_member(client, new_email(), PASSWORD)
        try:
            token = client.cookies.get(COOKIE)
            assert token
            suspended = await client.post(f"/api/admin/members/{member['user']['id']}/suspend", json={"reason": "abuse"}, headers=bearer(admin))
            assert suspended.status_code == 200, suspended.text
            refreshed = await client.post("/api/auth/refresh", headers=with_cookie(token))
            assert refreshed.status_code == 401, refreshed.text
        finally:
            await cleanup(admin["user"], member["user"])


@pytest.mark.asyncio
async def test_reuse_revokes_other_login_families_too():
    async with client_from() as client_a, client_from() as client_b:
        body = await signup_member(client_a, new_email(), PASSWORD)
        try:
            login_b = await client_b.post("/api/auth/login", json={"email": body["user"]["email"], "password": PASSWORD})
            assert login_b.status_code == 200, login_b.text
            token_b = client_b.cookies.get(COOKIE)
            assert token_b
            token_a = client_a.cookies.get(COOKIE)
            assert (await client_a.post("/api/auth/refresh")).status_code == 200
            await age_use_past_grace(token_a)
            assert (await client_a.post("/api/auth/refresh", headers=with_cookie(token_a))).status_code == 401
            other = await client_b.post("/api/auth/refresh", headers=with_cookie(token_b))
            assert other.status_code == 401, other.text
            assert (await client_b.get("/api/bot-config", headers=bearer(login_b.json()))).status_code == 401
        finally:
            await cleanup(body["user"])
