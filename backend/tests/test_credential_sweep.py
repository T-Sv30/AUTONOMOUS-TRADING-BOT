"""Follow-up to M2: a key connection that stopped halfway raises one alert for the member and each admin."""

from datetime import UTC, datetime, timedelta

import pytest
from fakes import FakeDB

from services.credential_sweep_v2 import ADMIN_ALERT, MEMBER_ALERT, STALE_PENDING_SECONDS, CredentialSweepV2

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def credential(record_id: str, status: str, *, user_id: str = "m1", exchange: str = "kraken", age_seconds: int = 600) -> dict:
    return {
        "id": record_id,
        "user_id": user_id,
        "exchange": exchange,
        "key_last4": "abcd",
        "status": status,
        "sealed": {"v": 1, "token": "opaque"},
        "created_at": (NOW - timedelta(seconds=age_seconds)).isoformat(),
    }


async def seeded(*records: dict) -> FakeDB:
    db = FakeDB()
    await db.users.insert_one({"id": "a1", "roles": ["admin"], "status": "active"})
    await db.users.insert_one({"id": "a2", "roles": ["admin"], "status": "suspended"})
    await db.users.insert_one({"id": "m1", "roles": ["member"], "status": "active"})
    for record in records:
        await db.exchange_credentials.insert_one(record)
    return db


@pytest.mark.asyncio
async def test_pending_without_active_alerts_member_and_active_admins_once():
    db = await seeded(credential("old", "replaced"), credential("new", "pending"))
    sweep = CredentialSweepV2(db)

    assert await sweep.sweep(now=NOW) == 1
    by_user = {(alert["user_id"], alert["type"]) for alert in db.alerts.docs}
    assert by_user == {("m1", MEMBER_ALERT), ("a1", ADMIN_ALERT)}
    member_alert = next(alert for alert in db.alerts.docs if alert["user_id"] == "m1")
    assert member_alert["severity"] == "critical"
    assert "Connect the key again" in member_alert["message"]
    assert "opaque" not in str(db.alerts.docs)

    # The record is marked, so the next sweep stays quiet.
    assert await sweep.sweep(now=NOW + timedelta(minutes=5)) == 0
    assert len(db.alerts.docs) == 2


@pytest.mark.asyncio
async def test_no_alert_while_an_active_key_exists():
    db = await seeded(credential("live", "active"), credential("orphan", "pending"))
    assert await CredentialSweepV2(db).sweep(now=NOW) == 0
    assert db.alerts.docs == []


@pytest.mark.asyncio
async def test_a_connection_still_in_progress_is_left_alone():
    db = await seeded(credential("new", "pending", age_seconds=STALE_PENDING_SECONDS - 30))
    assert await CredentialSweepV2(db).sweep(now=NOW) == 0
    assert db.alerts.docs == []


@pytest.mark.asyncio
async def test_sweep_changes_no_credential_state():
    db = await seeded(credential("old", "replaced"), credential("new", "pending"))
    await CredentialSweepV2(db).sweep(now=NOW)
    statuses = {doc["id"]: doc["status"] for doc in db.exchange_credentials.docs}
    assert statuses == {"old": "replaced", "new": "pending"}
    assert all("sealed" in doc for doc in db.exchange_credentials.docs)
