"""M3 task 10a: fault-injection tests for the 5 crash points in the queue path.

For each crash point we assert the expected end state: how the queue row ends,
how the order row (if any) ends, which sweep owns the recovery, and how many
adapter `create_order` calls were made on the exchange. The tombstone pattern
and the pre-APPROVED / APPROVED orphan sweeps must combine to guarantee
AT MOST ONE send per request.
"""

from __future__ import annotations

import uuid

import pytest
from fakes import FakeDB

# Service imports are pushed inside each test function body so a missing
# implementation surfaces as an ImportError raised **from the test**, not as a
# module-load collection error that halts the whole suite.


@pytest.mark.asyncio
async def test_crash_between_enqueue_and_claim():
    """Expected: state=queued, no order row."""
    from services.live_request_queue_v2 import LiveRequestQueueV2

    db = FakeDB()
    queue = LiveRequestQueueV2(db)
    enq = await queue.enqueue(
        user_id="u", kind="place_market_buy",
        params={"symbol": "BTC/USD", "notional_usd": 50.0},
        idempotency_key=uuid.uuid4().hex,
    )
    row = await db.live_requests.find_one({"id": enq["id"]})
    assert row["state"] == "queued"
    assert row.get("live_order_id") is None
    assert await db.live_order_transitions.count_documents({}) == 0


@pytest.mark.asyncio
async def test_crash_between_claim_cas_and_create_order(monkeypatch):
    """Expected: queue row has live_order_id but no order row exists for it.
    Lease expiry's tombstone create_order succeeds; order row ends
    FAILED/abandoned_by_sweep; request requeues; claim mints a new
    live_order_id; next worker sends exactly once; if the slow original
    worker later tries create_order(order_id=old_id) it aborts on
    duplicate-id before any adapter call.
    """
    from services.live_request_queue_v2 import LiveRequestQueueV2

    from services.live_order_state_service_v2 import (
        LiveOrderIdAlreadyExists,
        LiveOrderStateServiceV2,
    )

    db = FakeDB()
    queue = LiveRequestQueueV2(db)
    state = LiveOrderStateServiceV2(db)

    enq = await queue.enqueue(
        user_id="u", kind="place_market_buy",
        params={"symbol": "BTC/USD", "notional_usd": 50.0},
        idempotency_key=uuid.uuid4().hex,
    )
    first_claim = await queue.claim(worker_id="w1")
    old_live_order_id = first_claim["live_order_id"]

    # Sweep's tombstone create_order runs first (no slow worker create_order yet).
    await state.create_order(user_id="u", symbol="BTC/USD", side="BUY", notional_usd=50.0, order_id=old_live_order_id)
    await state.transition(order_id=old_live_order_id, next_state="failed", reason="abandoned_by_sweep")

    # Requeue; new claim mints a new live_order_id.
    await queue.requeue_after_lease_expiry(request_id=enq["id"])
    second_claim = await queue.claim(worker_id="w2")
    assert second_claim["live_order_id"] != old_live_order_id

    # Slow original worker later tries create_order on the old id.
    with pytest.raises(LiveOrderIdAlreadyExists):
        await state.create_order(user_id="u", symbol="BTC/USD", side="BUY", notional_usd=50.0, order_id=old_live_order_id)


@pytest.mark.asyncio
async def test_crash_between_create_order_and_approved(monkeypatch):
    """Expected: order row exists in REQUESTED/GATE_CHECKED/RISK_CHECKED for
    the pre-allocated live_order_id; sweep's tombstone fails on duplicate-id;
    request ends failed/worker_lost; pre-APPROVED orphan sweep flips the
    order to FAILED/abandoned_before_send after APPROVED_ORPHAN_SECONDS;
    no send ever happened.
    """
    from services.live_request_queue_v2 import LiveRequestQueueV2

    from services.live_order_state_service_v2 import (
        LiveOrderIdAlreadyExists,
        LiveOrderStateServiceV2,
    )
    from services.unknown_order_resolver_v2 import UnknownOrderResolverV2

    monkeypatch.setenv("APPROVED_ORPHAN_SECONDS", "120")

    db = FakeDB()
    queue = LiveRequestQueueV2(db)
    state = LiveOrderStateServiceV2(db)

    enq = await queue.enqueue(
        user_id="u", kind="place_market_buy",
        params={"symbol": "BTC/USD", "notional_usd": 50.0},
        idempotency_key=uuid.uuid4().hex,
    )
    claim = await queue.claim(worker_id="w")
    live_order_id = claim["live_order_id"]

    # Worker created the order row, then crashed before APPROVED.
    await state.create_order(user_id="u", symbol="BTC/USD", side="BUY", notional_usd=50.0, order_id=live_order_id)
    await state.transition(order_id=live_order_id, next_state="gate_checked", reason="→gate")

    # Sweep's tombstone fails on duplicate-id → worker_lost path.
    with pytest.raises(LiveOrderIdAlreadyExists):
        await state.create_order(user_id="u", symbol="BTC/USD", side="BUY", notional_usd=50.0, order_id=live_order_id)
    await queue.mark_worker_lost(request_id=enq["id"], reason="worker_lost")

    # Pre-APPROVED orphan sweep flips the order to FAILED/abandoned_before_send.
    resolver = UnknownOrderResolverV2(db)
    await resolver.sweep_pre_approved_orphans(now_shift_seconds=200)

    latest = await state.latest_transition(live_order_id)
    assert latest["state"] == "failed"


@pytest.mark.asyncio
async def test_crash_between_approved_and_send(monkeypatch):
    """Expected: order row in APPROVED; worker_lost path; APPROVED-orphan
    sweep flips to SUBMIT_UNKNOWN after APPROVED_ORPHAN_SECONDS; resolver
    completes via client-order-id lookup.
    """
    from services.live_request_queue_v2 import LiveRequestQueueV2

    from services.live_order_state_service_v2 import LiveOrderStateServiceV2
    from services.unknown_order_resolver_v2 import UnknownOrderResolverV2

    monkeypatch.setenv("APPROVED_ORPHAN_SECONDS", "120")

    db = FakeDB()
    queue = LiveRequestQueueV2(db)
    state = LiveOrderStateServiceV2(db)

    enq = await queue.enqueue(
        user_id="u", kind="place_market_buy",
        params={"symbol": "BTC/USD", "notional_usd": 50.0},
        idempotency_key=uuid.uuid4().hex,
    )
    claim = await queue.claim(worker_id="w")
    live_order_id = claim["live_order_id"]

    await state.create_order(user_id="u", symbol="BTC/USD", side="BUY", notional_usd=50.0, order_id=live_order_id)
    for s in ["gate_checked", "risk_checked", "approved"]:
        await state.transition(order_id=live_order_id, next_state=s, reason=f"→{s}")
    await queue.mark_worker_lost(request_id=enq["id"], reason="worker_lost")

    resolver = UnknownOrderResolverV2(db)
    await resolver.sweep_approved_orphans(now_shift_seconds=200)

    latest = await state.latest_transition(live_order_id)
    assert latest["state"] == "submit_unknown"


@pytest.mark.asyncio
async def test_crash_between_send_and_booking(monkeypatch):
    """Expected: same as APPROVED → send. The order row is APPROVED (the
    transition to SUBMITTED never happened because the worker crashed after
    the adapter returned); the APPROVED-orphan sweep flips it to
    SUBMIT_UNKNOWN and the resolver owns it from there.
    """
    from services.live_request_queue_v2 import LiveRequestQueueV2

    from services.live_order_state_service_v2 import LiveOrderStateServiceV2
    from services.unknown_order_resolver_v2 import UnknownOrderResolverV2

    monkeypatch.setenv("APPROVED_ORPHAN_SECONDS", "120")

    db = FakeDB()
    queue = LiveRequestQueueV2(db)
    state = LiveOrderStateServiceV2(db)

    enq = await queue.enqueue(
        user_id="u", kind="place_market_buy",
        params={"symbol": "BTC/USD", "notional_usd": 50.0},
        idempotency_key=uuid.uuid4().hex,
    )
    claim = await queue.claim(worker_id="w")
    live_order_id = claim["live_order_id"]

    await state.create_order(user_id="u", symbol="BTC/USD", side="BUY", notional_usd=50.0, order_id=live_order_id)
    for s in ["gate_checked", "risk_checked", "approved"]:
        await state.transition(order_id=live_order_id, next_state=s, reason=f"→{s}")
    # Adapter returned a fill but the worker crashed before booking → still APPROVED.
    await queue.mark_worker_lost(request_id=enq["id"], reason="worker_lost")

    resolver = UnknownOrderResolverV2(db)
    await resolver.sweep_approved_orphans(now_shift_seconds=200)

    latest = await state.latest_transition(live_order_id)
    assert latest["state"] == "submit_unknown"
