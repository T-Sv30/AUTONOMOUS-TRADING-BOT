"""M2 task 11: risk limit changes are recorded with who, what and when."""

import os
import uuid

os.environ.setdefault("DEBUG", "True")
os.environ.setdefault("JWT_SECRET", "test-secret-for-risk-history-more-than-32-chars")
os.environ.setdefault("CORS_ORIGINS", "http://localhost:3000")
os.environ.setdefault("MARKET_DATA_SOURCE", "simulated")
os.environ.setdefault("TRADING_MODE", "paper")
os.environ.setdefault("RUNTIME_ROLE", "api")
os.environ.setdefault("API_EMBED_BOT_MANAGER", "false")
os.environ.setdefault("RUN_MONGO_INDEX_BOOTSTRAP", "false")

from contextlib import asynccontextmanager

import httpx
import pytest
from auth_helpers import signup_member

from app_factory import create_app
from app_state import db


@asynccontextmanager
async def members(count: int = 1):
    emails = [f"risk-history-{uuid.uuid4().hex}@example.com" for _ in range(count)]
    user_ids = []
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app()), base_url="http://testserver") as client:
            result = []
            for email in emails:
                body = await signup_member(client, email, "RiskHistoryPassword123!")
                user_ids.append(body["user"]["id"])
                result.append((body["user"]["id"], {"Authorization": f"Bearer {body['access_token']}"}))
            yield client, result
    finally:
        await db.users.delete_many({"email": {"$in": emails}})
        for collection_name in ["bot_configs", "portfolio_state", "auth_failures", "alerts", "risk_settings_history"]:
            await getattr(db, collection_name).delete_many({"user_id": {"$in": user_ids}})


@pytest.mark.asyncio
async def test_changed_limits_are_recorded_with_from_and_to():
    async with members() as (client, [(user_id, headers)]):
        first = await client.post("/api/bot-config", headers=headers, json={"max_daily_loss": 0.02, "cooldown_seconds": 30, "capital_floor": 5})
        assert first.status_code == 200, first.text
        second = await client.post("/api/bot-config", headers=headers, json={"max_daily_loss": 0.03, "cooldown_seconds": 60})  # signup seeds max_daily_loss at 0.015
        assert second.status_code == 200, second.text

        response = await client.get("/api/bot-config/history", headers=headers)
        assert response.status_code == 200, response.text
        history = response.json()["history"]
        assert len(history) == 2
        newest, oldest = history
        assert oldest["changes"] == {"max_daily_loss": {"from": 0.015, "to": 0.02}, "cooldown_seconds": {"from": None, "to": 30}}
        assert newest["changes"] == {
            "max_daily_loss": {"from": 0.02, "to": 0.03},
            "cooldown_seconds": {"from": 30, "to": 60},
        }
        assert newest["user_id"] == user_id and newest["changed_by"] == user_id
        assert newest["at"] > oldest["at"]
        assert "_id" not in newest

        limited = await client.get("/api/bot-config/history?limit=1", headers=headers)
        assert len(limited.json()["history"]) == 1
        assert (await client.get("/api/bot-config/history?limit=0", headers=headers)).status_code == 422
        assert (await client.get("/api/bot-config/history?limit=501", headers=headers)).status_code == 422


@pytest.mark.asyncio
async def test_unchanged_post_writes_no_history():
    async with members() as (client, [(user_id, headers)]):
        await client.post("/api/bot-config", headers=headers, json={"max_daily_loss": 0.02})
        assert await db.risk_settings_history.count_documents({"user_id": user_id}) == 1
        same = await client.post("/api/bot-config", headers=headers, json={"max_daily_loss": 0.02, "capital_floor": 7})
        empty = await client.post("/api/bot-config", headers=headers, json={})
        assert same.status_code == 200 and empty.status_code == 200
        assert await db.risk_settings_history.count_documents({"user_id": user_id}) == 1


@pytest.mark.asyncio
async def test_history_is_scoped_to_the_caller():
    async with members(2) as (client, [(_, headers_a), (_, headers_b)]):
        await client.post("/api/bot-config", headers=headers_a, json={"cooldown_seconds": 10})
        await client.post("/api/bot-config", headers=headers_b, json={"cooldown_seconds": 20})
        history_a = (await client.get("/api/bot-config/history", headers=headers_a)).json()["history"]
        history_b = (await client.get("/api/bot-config/history", headers=headers_b)).json()["history"]
        assert [row["changes"]["cooldown_seconds"]["to"] for row in history_a] == [10]
        assert [row["changes"]["cooldown_seconds"]["to"] for row in history_b] == [20]
