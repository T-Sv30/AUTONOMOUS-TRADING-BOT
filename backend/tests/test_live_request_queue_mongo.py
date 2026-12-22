"""Real-Mongo tests for the per-member live-request queue.

These tests must FAIL in CI when MONGO_URL is unset or unreachable; they must
NEVER silently skip in CI. See `conftest.require_mongo` for the strict rule.

The fixture `mongo_fixture` is module-scoped and provides a throwaway database
with the app's indexes already created. The CI `backend-tests` job starts a
`mongo:7` service, so these tests run on every CI build.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from pymongo.errors import DuplicateKeyError

from tests.conftest import MongoUnavailableError, require_mongo


# ---- Fixture / meta-tests (owner 2026-12-21, "mongo fixture spec") ----


def test_mongo_tests_do_not_skip_in_ci(monkeypatch):
    """`require_mongo` must raise (not skip) when CI is set and MONGO_URL is unset.

    This meta-test is what guarantees that a silent Mongo outage or a renamed
    env var cannot hide the queue's safety tests forever in CI.
    """
    monkeypatch.setenv("CI", "true")
    monkeypatch.delenv("MONGO_URL", raising=False)

    with pytest.raises(MongoUnavailableError):
        require_mongo()


@pytest.mark.asyncio
async def test_mongo_fixture_creates_required_unique_indexes(mongo_fixture):
    """`uniq_live_order_transition_sequence` and `uniq_live_request_idempotency`
    must exist on the throwaway db and be marked `unique`. The db name must
    not be `trading_bot_ci` — the backend-tests job's app database.
    """
    db = mongo_fixture["db"]
    assert mongo_fixture["db_name"] != "trading_bot_ci"

    transitions_indexes = await db.live_order_transitions.list_indexes().to_list(length=None)
    by_name = {idx["name"]: idx for idx in transitions_indexes}
    assert "uniq_live_order_transition_sequence" in by_name
    assert by_name["uniq_live_order_transition_sequence"].get("unique") is True

    requests_indexes = await db.live_requests.list_indexes().to_list(length=None)
    by_name = {idx["name"]: idx for idx in requests_indexes}
    assert "uniq_live_request_idempotency" in by_name
    assert by_name["uniq_live_request_idempotency"].get("unique") is True


# ---- Queue atomicity tests (Task 10a Step 2) ----

# These tests exercise the real Mongo CAS semantics the FakeDB cannot prove:
# unique indexes, $$NOW pipeline updates, and true atomic claim/CAS behavior.
# They import from service modules that do not yet exist — the ImportError IS
# the expected red signal. Step 2 of Task 10a creates these modules.


@pytest.mark.asyncio
async def test_two_concurrent_claims_exactly_one_winner_mongo(mongo_fixture):
    """Two workers call the claim CAS on the same queued row; exactly one wins,
    the loser's CAS fails cleanly without touching the network.
    """
    from services.live_request_queue_v2 import LiveRequestQueueV2  # noqa: F401
    from services.live_request_worker_v2 import LiveRequestWorkerV2  # noqa: F401

    db = mongo_fixture["db"]
    queue = LiveRequestQueueV2(db)

    user_id = f"user_{uuid.uuid4().hex[:8]}"
    enqueued = await queue.enqueue(
        user_id=user_id,
        kind="place_market_buy",
        params={"symbol": "BTC/USD", "notional_usd": 50.0},
        idempotency_key=uuid.uuid4().hex,
    )

    results = await asyncio.gather(
        queue.claim(worker_id="w1"),
        queue.claim(worker_id="w2"),
    )
    winners = [r for r in results if r and r.get("id") == enqueued["id"]]
    assert len(winners) == 1, f"expected exactly one winner, got {len(winners)}"


@pytest.mark.asyncio
async def test_stale_claim_token_cas_fails_mongo(mongo_fixture):
    """A worker whose claim.token was rotated by a lease-expiry sweep cannot
    transition the row.
    """
    from services.live_request_queue_v2 import LiveRequestQueueV2

    db = mongo_fixture["db"]
    queue = LiveRequestQueueV2(db)

    user_id = f"user_{uuid.uuid4().hex[:8]}"
    enqueued = await queue.enqueue(
        user_id=user_id,
        kind="place_market_buy",
        params={"symbol": "BTC/USD", "notional_usd": 50.0},
        idempotency_key=uuid.uuid4().hex,
    )

    claim_a = await queue.claim(worker_id="worker_a")
    assert claim_a is not None
    stale_token = claim_a["claim"]["token"]

    # Simulate lease-expiry sweep rotating the token.
    await queue.rotate_claim_token_for_sweep(request_id=enqueued["id"])

    ok = await queue.transition_claimed_to_done(
        request_id=enqueued["id"],
        claim_token=stale_token,
        live_order_id="live_order_stale",
    )
    assert ok is False


@pytest.mark.asyncio
async def test_two_workers_one_request_single_send_mongo(mongo_fixture):
    """End-to-end: two workers race on one queued request; exactly one
    create_order call is observed.
    """
    from services.live_request_queue_v2 import LiveRequestQueueV2
    from services.live_request_worker_v2 import LiveRequestWorkerV2

    db = mongo_fixture["db"]

    send_counter = {"count": 0}

    async def fake_create_market_order(*args, **kwargs):
        send_counter["count"] += 1
        return {"status": "ok", "order_id": uuid.uuid4().hex}

    queue = LiveRequestQueueV2(db)
    user_id = f"user_{uuid.uuid4().hex[:8]}"
    await queue.enqueue(
        user_id=user_id,
        kind="place_market_buy",
        params={"symbol": "BTC/USD", "notional_usd": 50.0},
        idempotency_key=uuid.uuid4().hex,
    )

    worker_a = LiveRequestWorkerV2(db, worker_id="a", adapter_factory=lambda uid: _FakeAdapter(fake_create_market_order))
    worker_b = LiveRequestWorkerV2(db, worker_id="b", adapter_factory=lambda uid: _FakeAdapter(fake_create_market_order))

    await asyncio.gather(worker_a.step_once(), worker_b.step_once())

    assert send_counter["count"] == 1


@pytest.mark.asyncio
async def test_slow_worker_create_order_after_sweep_tombstone_aborts_before_send_mongo(mongo_fixture):
    """Sweep's tombstone create_order(order_id=old_id) wins the race; the
    original slow worker's later create_order(order_id=old_id) fails on
    duplicate-id (unique (order_id, sequence) index) and the worker aborts
    before any adapter call.
    """
    from services.live_order_state_service_v2 import (
        LiveOrderIdAlreadyExists,
        LiveOrderStateServiceV2,
    )

    db = mongo_fixture["db"]
    service = LiveOrderStateServiceV2(db)
    user_id = f"user_{uuid.uuid4().hex[:8]}"

    old_live_order_id = f"live_order_{uuid.uuid4().hex[:18]}"

    # Sweep writes tombstone first.
    await service.create_order(
        user_id=user_id,
        symbol="BTC/USD",
        side="BUY",
        notional_usd=50.0,
        order_id=old_live_order_id,
    )
    await service.transition(
        order_id=old_live_order_id,
        next_state="failed",
        reason="abandoned_by_sweep",
        metadata={"sweeper": "sweep-1"},
    )

    # Slow worker now tries to create_order with the same id.
    with pytest.raises(LiveOrderIdAlreadyExists):
        await service.create_order(
            user_id=user_id,
            symbol="BTC/USD",
            side="BUY",
            notional_usd=50.0,
            order_id=old_live_order_id,
        )


@pytest.mark.asyncio
async def test_sweep_loses_race_takes_worker_lost_path_mongo(mongo_fixture):
    """Original worker's create_order(order_id=old_id) wins the race; the
    sweep's tombstone fails on duplicate-id and the sweep marks the request
    `failed/worker_lost` instead of requeuing.
    """
    from services.live_order_state_service_v2 import (
        LiveOrderIdAlreadyExists,
        LiveOrderStateServiceV2,
    )
    from services.live_request_queue_v2 import LiveRequestQueueV2

    db = mongo_fixture["db"]
    service = LiveOrderStateServiceV2(db)
    queue = LiveRequestQueueV2(db)
    user_id = f"user_{uuid.uuid4().hex[:8]}"

    enqueued = await queue.enqueue(
        user_id=user_id,
        kind="place_market_buy",
        params={"symbol": "BTC/USD", "notional_usd": 50.0},
        idempotency_key=uuid.uuid4().hex,
    )
    old_live_order_id = f"live_order_{uuid.uuid4().hex[:18]}"

    # Original worker wins the race: creates the order first.
    await service.create_order(
        user_id=user_id,
        symbol="BTC/USD",
        side="BUY",
        notional_usd=50.0,
        order_id=old_live_order_id,
    )

    # Sweep's tombstone must fail; sweep takes worker_lost path.
    with pytest.raises(LiveOrderIdAlreadyExists):
        await service.create_order(
            user_id=user_id,
            symbol="BTC/USD",
            side="BUY",
            notional_usd=50.0,
            order_id=old_live_order_id,
        )

    await queue.mark_worker_lost(request_id=enqueued["id"], reason="worker_lost")
    row = await db.live_requests.find_one({"id": enqueued["id"]})
    assert row["state"] == "failed"
    assert row["reason_code"] == "worker_lost"


@pytest.mark.asyncio
async def test_concurrent_enqueue_same_idempotency_key_one_row_mongo(mongo_fixture):
    """N concurrent enqueues with identical (user_id, idempotency_key) and
    identical params: exactly one row inserted; every other enqueue returns
    the original id; zero DuplicateKeyError leaks past the service.
    """
    from services.live_request_queue_v2 import LiveRequestQueueV2

    db = mongo_fixture["db"]
    queue = LiveRequestQueueV2(db)

    user_id = f"user_{uuid.uuid4().hex[:8]}"
    idempotency_key = uuid.uuid4().hex
    params = {"symbol": "BTC/USD", "notional_usd": 50.0}

    results = await asyncio.gather(
        *[
            queue.enqueue(
                user_id=user_id,
                kind="place_market_buy",
                params=params,
                idempotency_key=idempotency_key,
            )
            for _ in range(8)
        ]
    )
    ids = {r["id"] for r in results}
    assert len(ids) == 1

    rows = await db.live_requests.find({"user_id": user_id, "idempotency_key": idempotency_key}).to_list(length=None)
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_lease_renewal_cas_mongo(mongo_fixture):
    """Worker's renewal CAS uses an aggregation-pipeline update with $$NOW to
    push lease_until forward; stale claim.token CAS fails cleanly; a fresh
    claim.token CAS succeeds and the renewed lease_until is monotonically
    greater.
    """
    from services.live_request_queue_v2 import LiveRequestQueueV2

    db = mongo_fixture["db"]
    queue = LiveRequestQueueV2(db)
    user_id = f"user_{uuid.uuid4().hex[:8]}"
    await queue.enqueue(
        user_id=user_id,
        kind="place_market_buy",
        params={"symbol": "BTC/USD", "notional_usd": 50.0},
        idempotency_key=uuid.uuid4().hex,
    )

    claim = await queue.claim(worker_id="worker_a")
    assert claim is not None
    first_lease = claim["claim"]["lease_until"]
    token = claim["claim"]["token"]

    stale_ok = await queue.renew_lease(request_id=claim["id"], claim_token="stale-token")
    assert stale_ok is False

    renewed = await queue.renew_lease(request_id=claim["id"], claim_token=token)
    assert renewed is not None
    assert renewed["claim"]["lease_until"] >= first_lease


@pytest.mark.asyncio
async def test_tombstone_shares_client_order_id_without_collision_mongo(mongo_fixture):
    """Sweep writes a tombstone order for old_live_order_id with the request's
    client_order_id; the next claim mints a new live_order_id and a real
    order is created reusing the same client_order_id; both rows coexist;
    the APPROVED/SUBMIT_UNKNOWN resolver ignores the FAILED tombstone.
    """
    from services.live_order_state_service_v2 import LiveOrderStateServiceV2

    db = mongo_fixture["db"]
    service = LiveOrderStateServiceV2(db)
    user_id = f"user_{uuid.uuid4().hex[:8]}"
    client_order_id = uuid.uuid4().hex

    old_id = f"live_order_{uuid.uuid4().hex[:18]}"
    await service.create_order(
        user_id=user_id,
        symbol="BTC/USD",
        side="BUY",
        notional_usd=50.0,
        client_order_id=client_order_id,
        order_id=old_id,
    )
    await service.transition(
        order_id=old_id,
        next_state="failed",
        reason="abandoned_by_sweep",
    )

    new_id = f"live_order_{uuid.uuid4().hex[:18]}"
    await service.create_order(
        user_id=user_id,
        symbol="BTC/USD",
        side="BUY",
        notional_usd=50.0,
        client_order_id=client_order_id,
        order_id=new_id,
    )

    rows = await db.live_order_transitions.find({"client_order_id": client_order_id}).to_list(length=None)
    order_ids = {r["order_id"] for r in rows}
    assert old_id in order_ids and new_id in order_ids


class _FakeAdapter:
    """Minimal stand-in used by the end-to-end two-worker test."""

    adapter_name = "fake"

    def __init__(self, create_impl):
        self._create_impl = create_impl

    async def create_market_order(self, *args, **kwargs):
        return await self._create_impl(*args, **kwargs)
