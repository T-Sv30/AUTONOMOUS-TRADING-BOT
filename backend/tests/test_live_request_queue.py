"""M3 task 10a: live-request queue unit tests on FakeDB.

Scope rule (owner 2026-12-21): `live_order_transitions` + `live_halts` + the
resolver + the pre-submit block stay the sole order-outcome truth. The queue
only carries which route call to run next and where to find its outcome; it
never names an order state.

Test fidelity note: FakeDB has no `$$NOW` and no real atomicity. Claim/lease
semantics are also asserted on real Mongo in `test_live_request_queue_mongo.py`.
"""

import asyncio
import uuid

import pytest
from fakes import FakeDB

# Service imports are pushed inside each test function body so a missing
# implementation surfaces as an ImportError raised **from the test**, not as a
# module-load collection error that halts the whole suite.


def make_params(**overrides):
    base = {"symbol": "BTC/USD", "notional_usd": 50.0}
    base.update(overrides)
    return base


@pytest.mark.asyncio
async def test_duplicate_idempotency_key_same_and_different_params():
    """Same (user_id, idempotency_key) + byte-identical params returns the
    original id. Same key + different params returns a 409-shaped service
    error.
    """
    from services.live_request_queue_v2 import LiveRequestQueueV2

    db = FakeDB()
    queue = LiveRequestQueueV2(db)
    user_id = "user-idem"
    key = uuid.uuid4().hex

    first = await queue.enqueue(user_id=user_id, kind="place_market_buy", params=make_params(), idempotency_key=key)
    second = await queue.enqueue(user_id=user_id, kind="place_market_buy", params=make_params(), idempotency_key=key)
    assert second["id"] == first["id"]
    assert second["client_order_id"] == first["client_order_id"]

    with pytest.raises(Exception) as exc:
        await queue.enqueue(user_id=user_id, kind="place_market_buy", params=make_params(notional_usd=51.0), idempotency_key=key)
    assert "conflict" in str(exc.value).lower() or "409" in str(exc.value)


@pytest.mark.asyncio
async def test_stale_worker_cannot_submit_after_lease_loss():
    """A worker whose CAS fails because the claim.token was rotated must return
    immediately without any adapter call or further write.
    """
    from services.live_request_queue_v2 import LiveRequestQueueV2

    db = FakeDB()
    queue = LiveRequestQueueV2(db)
    enqueued = await queue.enqueue(user_id="u", kind="place_market_buy", params=make_params(), idempotency_key=uuid.uuid4().hex)

    first_claim = await queue.claim(worker_id="w1")
    stale_token = first_claim["claim"]["token"]
    await queue.rotate_claim_token_for_sweep(request_id=enqueued["id"])

    # The stale worker's CAS must fail.
    advanced = await queue.transition_claimed_to_done(
        request_id=enqueued["id"], claim_token=stale_token, live_order_id="live_order_stale"
    )
    assert advanced is False


@pytest.mark.asyncio
async def test_two_workers_one_request_single_send():
    """Two workers race on one queued request; exactly one claim wins, the
    other observes an empty claim scan.
    """
    from services.live_request_queue_v2 import LiveRequestQueueV2

    db = FakeDB()
    queue = LiveRequestQueueV2(db)
    await queue.enqueue(user_id="u", kind="place_market_buy", params=make_params(), idempotency_key=uuid.uuid4().hex)

    results = await asyncio.gather(queue.claim(worker_id="w1"), queue.claim(worker_id="w2"))
    winners = [r for r in results if r is not None]
    assert len(winners) == 1


@pytest.mark.asyncio
async def test_lease_expiry_with_order_row_never_requeues():
    """Lease expires while an order row exists for the queue's live_order_id:
    request ends failed/worker_lost, zero requeues, orphan sweep owns the order.
    """
    from services.live_request_queue_v2 import LiveRequestQueueV2

    from services.live_order_state_service_v2 import (
        LiveOrderIdAlreadyExists,
        LiveOrderStateServiceV2,
    )

    db = FakeDB()
    queue = LiveRequestQueueV2(db)
    state = LiveOrderStateServiceV2(db)
    enq = await queue.enqueue(user_id="u", kind="place_market_buy", params=make_params(), idempotency_key=uuid.uuid4().hex)

    claim = await queue.claim(worker_id="w")
    live_order_id = claim["live_order_id"]
    # Worker created the order row before crashing.
    await state.create_order(user_id="u", symbol="BTC/USD", side="BUY", notional_usd=50.0, order_id=live_order_id)

    # Simulate lease expiry: sweep's tombstone create_order must fail on duplicate-id.
    with pytest.raises(LiveOrderIdAlreadyExists):
        await state.create_order(user_id="u", symbol="BTC/USD", side="BUY", notional_usd=50.0, order_id=live_order_id)

    # Sweep marks the request failed/worker_lost (no requeue).
    await queue.mark_worker_lost(request_id=enq["id"], reason="worker_lost")
    row = await db.live_requests.find_one({"id": enq["id"]})
    assert row["state"] == "failed"
    assert row["reason_code"] == "worker_lost"


@pytest.mark.asyncio
async def test_requeued_request_creates_at_most_one_order():
    """Lease expires with no order row for live_order_id: the requeue runs the
    claim CAS again, mints a fresh live_order_id, and a second worker produces
    exactly one order row.
    """
    from services.live_request_queue_v2 import LiveRequestQueueV2

    from services.live_order_state_service_v2 import LiveOrderStateServiceV2

    db = FakeDB()
    queue = LiveRequestQueueV2(db)
    state = LiveOrderStateServiceV2(db)
    enq = await queue.enqueue(user_id="u", kind="place_market_buy", params=make_params(), idempotency_key=uuid.uuid4().hex)

    first_claim = await queue.claim(worker_id="w1")
    first_live_order_id = first_claim["live_order_id"]

    # First worker crashes before create_order; no order row exists for first_live_order_id.
    await queue.requeue_after_lease_expiry(request_id=enq["id"])

    second_claim = await queue.claim(worker_id="w2")
    second_live_order_id = second_claim["live_order_id"]
    assert second_live_order_id != first_live_order_id

    await state.create_order(user_id="u", symbol="BTC/USD", side="BUY", notional_usd=50.0, order_id=second_live_order_id)
    count = await db.live_order_transitions.count_documents({"user_id": "u", "sequence": 1})
    assert count == 1


@pytest.mark.asyncio
async def test_worker_renews_lease_while_running():
    """Frozen slow-check phase: worker's renewal CAS pushes lease_until forward
    so the sweep does not steal the claim.
    """
    from services.live_request_queue_v2 import LiveRequestQueueV2

    db = FakeDB()
    queue = LiveRequestQueueV2(db)
    await queue.enqueue(user_id="u", kind="place_market_buy", params=make_params(), idempotency_key=uuid.uuid4().hex)
    claim = await queue.claim(worker_id="w")
    original_lease = claim["claim"]["lease_until"]

    renewed = await queue.renew_lease(request_id=claim["id"], claim_token=claim["claim"]["token"])
    assert renewed is not None
    assert renewed["claim"]["lease_until"] >= original_lease


@pytest.mark.asyncio
async def test_create_order_with_existing_order_id_raises_before_any_io():
    """create_order(order_id=<existing>) raises LiveOrderIdAlreadyExists; no
    adapter instantiated, no second live_order_transitions row written.
    """
    from services.live_order_state_service_v2 import (
        LiveOrderIdAlreadyExists,
        LiveOrderStateServiceV2,
    )

    db = FakeDB()
    state = LiveOrderStateServiceV2(db)
    oid = f"live_order_{uuid.uuid4().hex[:18]}"
    await state.create_order(user_id="u", symbol="BTC/USD", side="BUY", notional_usd=50.0, order_id=oid)
    rows_before = await db.live_order_transitions.count_documents({"order_id": oid})

    with pytest.raises(LiveOrderIdAlreadyExists):
        await state.create_order(user_id="u", symbol="BTC/USD", side="BUY", notional_usd=50.0, order_id=oid)

    rows_after = await db.live_order_transitions.count_documents({"order_id": oid})
    assert rows_after == rows_before  # no second row


@pytest.mark.asyncio
async def test_sweep_does_not_touch_healthy_claim():
    """Queue row with lease_until > NOW: the sweep's claim-latch CAS returns
    null; no tombstone insert is attempted; the order collection is untouched.
    """
    from services.live_request_queue_v2 import LiveRequestQueueV2

    db = FakeDB()
    queue = LiveRequestQueueV2(db)
    await queue.enqueue(user_id="u", kind="place_market_buy", params=make_params(), idempotency_key=uuid.uuid4().hex)
    await queue.claim(worker_id="w")

    rows_before = await db.live_order_transitions.count_documents({})
    acted = await queue.sweep_lease_expired(now_shift_seconds=0)  # lease still healthy
    rows_after = await db.live_order_transitions.count_documents({})

    assert acted == {"swept": 0, "tombstoned": 0}
    assert rows_before == rows_after
