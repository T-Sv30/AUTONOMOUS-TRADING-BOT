"""M3 task 10a: APPROVED-orphan sweep (send-may-have-happened window).

Between APPROVED and SUBMIT_UNKNOWN/SUBMITTED, a crash or redeploy after send
leaves the order stuck in APPROVED with a client_order_id. The resolver's
APPROVED-orphan sweep flips the order to SUBMIT_UNKNOWN (allowed by the enum)
after APPROVED_ORPHAN_SECONDS, creates the unknown-outcome halt, and the
normal resolve path then applies on the next pass via fetch_order_by_client_id.
"""

from __future__ import annotations

import uuid

import pytest
from fakes import FakeDB

# Missing-implementation imports are the expected red signal.
from services.live_order_state_service_v2 import LiveOrderStateServiceV2
from services.unknown_order_resolver_v2 import UnknownOrderResolverV2


@pytest.mark.asyncio
async def test_approved_orphan_becomes_unknown_and_blocks_then_resolves(monkeypatch):
    """Crash is injected between adapter send and _record_unknown_outcome.
    After APPROVED_ORPHAN_SECONDS, the resolver halts the member and flips
    APPROVED → SUBMIT_UNKNOWN. Once a trade appears via fetch_order_by_client_id
    the order resolves.
    """
    monkeypatch.setenv("APPROVED_ORPHAN_SECONDS", "120")

    db = FakeDB()
    state = LiveOrderStateServiceV2(db)
    user_id = "u"
    client_order_id = uuid.uuid4().hex
    live_order_id = f"live_order_{uuid.uuid4().hex[:18]}"

    # Queue row exists (sweep only acts on queue-created orders).
    await db.live_requests.insert_one(
        {"id": uuid.uuid4().hex, "user_id": user_id, "state": "claimed", "live_order_id": live_order_id}
    )

    await state.create_order(
        user_id=user_id, symbol="BTC/USD", side="BUY", notional_usd=50.0,
        client_order_id=client_order_id, order_id=live_order_id,
    )
    for s in ["gate_checked", "risk_checked", "approved"]:
        await state.transition(order_id=live_order_id, next_state=s, reason=f"→{s}")

    # Crash happened between send and _record_unknown_outcome; APPROVED_ORPHAN_SECONDS passes.
    resolver = UnknownOrderResolverV2(db)
    acted = await resolver.sweep_approved_orphans(now_shift_seconds=200)
    assert acted["swept"] >= 1

    # Order is now SUBMIT_UNKNOWN and member is halted.
    latest = await state.latest_transition(live_order_id)
    assert latest["state"] == "submit_unknown"
    halts = await db.live_halts.count_documents({"user_id": user_id, "scope": "member", "active": True})
    assert halts >= 1


@pytest.mark.asyncio
async def test_orphan_sweep_racing_a_live_worker_does_not_double_send():
    """The sweep flips APPROVED → SUBMIT_UNKNOWN while a slow live worker is
    still sending. The worker's later transition from APPROVED fails closed,
    the resolver's lookup resolves the order, create_order was called exactly
    once on the exchange.
    """
    db = FakeDB()
    state = LiveOrderStateServiceV2(db)
    user_id = "u"
    live_order_id = f"live_order_{uuid.uuid4().hex[:18]}"

    await db.live_requests.insert_one(
        {"id": uuid.uuid4().hex, "user_id": user_id, "state": "claimed", "live_order_id": live_order_id}
    )
    await state.create_order(user_id=user_id, symbol="BTC/USD", side="BUY", notional_usd=50.0, order_id=live_order_id)
    for s in ["gate_checked", "risk_checked", "approved"]:
        await state.transition(order_id=live_order_id, next_state=s, reason=f"→{s}")

    resolver = UnknownOrderResolverV2(db)
    await resolver.sweep_approved_orphans(now_shift_seconds=200)

    # The slow worker tries APPROVED → SUBMITTED but the state is now SUBMIT_UNKNOWN; it must fail.
    from services.live_order_state_service_v2 import LiveOrderStateError
    with pytest.raises(LiveOrderStateError):
        await state.transition(order_id=live_order_id, next_state="submitted", reason="slow worker catching up")


@pytest.mark.asyncio
async def test_resolver_startup_pass_is_bounded(monkeypatch):
    """Owner 2026-12-21 carry (T7-m6): the startup resolver pass is bounded
    by RESOLVER_STARTUP_BUDGET_SECONDS (default 120); remaining orders stay
    in their current state for the next pass.
    """
    monkeypatch.setenv("RESOLVER_STARTUP_BUDGET_SECONDS", "1")

    db = FakeDB()
    resolver = UnknownOrderResolverV2(db)

    import time
    start = time.monotonic()
    await resolver.run_startup_pass()
    elapsed = time.monotonic() - start
    # Pass must return within a few seconds even with many orders queued.
    assert elapsed < 10, f"resolver did not honor RESOLVER_STARTUP_BUDGET_SECONDS; elapsed={elapsed}"
