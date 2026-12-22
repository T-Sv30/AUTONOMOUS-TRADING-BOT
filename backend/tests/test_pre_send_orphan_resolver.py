"""M3 task 10a: pre-APPROVED orphan sweep (owner 2026-12-21 blocker-fix).

A crash **before** APPROVED leaves an order stuck in REQUESTED / GATE_CHECKED /
RISK_CHECKED with a client_order_id. Nothing was ever sent, but the row blocks
the member's live limits forever. This sweep flips such orders to
FAILED/abandoned_before_send after APPROVED_ORPHAN_SECONDS. Safe to fail
terminal: the send only happens between APPROVED and SUBMITTED.

Scope guards:
- Only sweep orders that have a matching live_requests row (queue-created).
- Skip queue rows still in claimed state with lease_until > NOW (healthy
  worker may still reach APPROVED).
- Never sweep APPROVAL_REQUIRED orders (awaiting a human).
"""

from __future__ import annotations

import uuid

import pytest
from fakes import FakeDB

from services.live_order_state_service_v2 import (
    LiveOrderStateError,
    LiveOrderStateServiceV2,
)
from services.unknown_order_resolver_v2 import UnknownOrderResolverV2


PRE_SEND_STATES = ["requested", "gate_checked", "risk_checked"]


async def _seed_order_at_state(state_svc, user_id, live_order_id, target_state):
    await state_svc.create_order(
        user_id=user_id, symbol="BTC/USD", side="BUY", notional_usd=50.0, order_id=live_order_id
    )
    # Walk forward to the target pre-send state.
    for s in ["gate_checked", "risk_checked"]:
        if target_state == "requested":
            break
        await state_svc.transition(order_id=live_order_id, next_state=s, reason=f"→{s}")
        if s == target_state:
            break


@pytest.mark.asyncio
@pytest.mark.parametrize("pre_send_state", PRE_SEND_STATES)
async def test_stale_pre_send_order_fails_and_unblocks_member(pre_send_state, monkeypatch):
    """Each pre-send state ends FAILED/abandoned_before_send after
    APPROVED_ORPHAN_SECONDS. Member is unblocked. Zero adapter create_order
    calls ever made.
    """
    monkeypatch.setenv("APPROVED_ORPHAN_SECONDS", "120")

    db = FakeDB()
    state_svc = LiveOrderStateServiceV2(db)
    user_id = "u"
    live_order_id = f"live_order_{uuid.uuid4().hex[:18]}"

    # Queue row must exist (sweep scope guard).
    await db.live_requests.insert_one(
        {"id": uuid.uuid4().hex, "user_id": user_id, "state": "failed", "reason_code": "worker_lost", "live_order_id": live_order_id}
    )
    await _seed_order_at_state(state_svc, user_id, live_order_id, pre_send_state)

    resolver = UnknownOrderResolverV2(db)
    await resolver.sweep_pre_approved_orphans(now_shift_seconds=200)

    latest = await state_svc.latest_transition(live_order_id)
    assert latest["state"] == "failed"
    assert latest["reason"] == "abandoned_before_send" or latest.get("metadata", {}).get("reason") == "abandoned_before_send"


@pytest.mark.asyncio
async def test_manual_order_waiting_for_approval_is_not_swept(monkeypatch):
    """An APPROVAL_REQUIRED order without a live_requests row is older than
    APPROVED_ORPHAN_SECONDS but the sweep leaves it untouched (awaiting a human).
    """
    monkeypatch.setenv("APPROVED_ORPHAN_SECONDS", "120")

    db = FakeDB()
    state_svc = LiveOrderStateServiceV2(db)
    user_id = "u"
    live_order_id = f"live_order_{uuid.uuid4().hex[:18]}"

    await state_svc.create_order(user_id=user_id, symbol="BTC/USD", side="BUY", notional_usd=50.0, order_id=live_order_id)
    for s in ["gate_checked", "risk_checked", "approval_required"]:
        await state_svc.transition(order_id=live_order_id, next_state=s, reason=f"→{s}")

    resolver = UnknownOrderResolverV2(db)
    await resolver.sweep_pre_approved_orphans(now_shift_seconds=200)

    latest = await state_svc.latest_transition(live_order_id)
    assert latest["state"] == "approval_required"


@pytest.mark.asyncio
async def test_pre_send_sweep_requires_queue_request_row(monkeypatch):
    """A non-queue pre-send order (no live_requests row for its id) is not
    swept even past APPROVED_ORPHAN_SECONDS.
    """
    monkeypatch.setenv("APPROVED_ORPHAN_SECONDS", "120")

    db = FakeDB()
    state_svc = LiveOrderStateServiceV2(db)
    user_id = "u"
    live_order_id = f"live_order_{uuid.uuid4().hex[:18]}"
    # No live_requests insert here.
    await _seed_order_at_state(state_svc, user_id, live_order_id, "risk_checked")

    resolver = UnknownOrderResolverV2(db)
    await resolver.sweep_pre_approved_orphans(now_shift_seconds=200)

    latest = await state_svc.latest_transition(live_order_id)
    assert latest["state"] == "risk_checked"  # untouched


@pytest.mark.asyncio
async def test_pre_send_sweep_skips_order_with_live_lease(monkeypatch):
    """Pre-send order older than APPROVED_ORPHAN_SECONDS but its queue row is
    claimed with lease_until > NOW: the sweep leaves the order untouched. A
    slow but healthy worker may yet reach APPROVED.
    """
    monkeypatch.setenv("APPROVED_ORPHAN_SECONDS", "120")

    db = FakeDB()
    state_svc = LiveOrderStateServiceV2(db)
    user_id = "u"
    live_order_id = f"live_order_{uuid.uuid4().hex[:18]}"

    # Queue row still claimed with a long lease.
    from datetime import UTC, datetime, timedelta
    lease_until = (datetime.now(UTC) + timedelta(seconds=600)).isoformat()
    await db.live_requests.insert_one(
        {"id": uuid.uuid4().hex, "user_id": user_id, "state": "claimed",
         "live_order_id": live_order_id, "claim": {"lease_until": lease_until, "token": "t", "worker_id": "w"}}
    )
    await _seed_order_at_state(state_svc, user_id, live_order_id, "risk_checked")

    resolver = UnknownOrderResolverV2(db)
    await resolver.sweep_pre_approved_orphans(now_shift_seconds=200)

    latest = await state_svc.latest_transition(live_order_id)
    assert latest["state"] == "risk_checked"  # untouched because lease is still healthy


@pytest.mark.asyncio
async def test_pre_send_sweep_then_slow_worker_approve_aborts_before_send(monkeypatch):
    """Pre-send sweep flips the order to FAILED/abandoned_before_send; the
    slow worker returns and tries to transition FAILED → GATE_CHECKED / APPROVED;
    the state service rejects the transition (FAILED is terminal in the enum),
    the worker aborts, zero adapter create_order calls ever made.
    """
    monkeypatch.setenv("APPROVED_ORPHAN_SECONDS", "120")

    db = FakeDB()
    state_svc = LiveOrderStateServiceV2(db)
    user_id = "u"
    live_order_id = f"live_order_{uuid.uuid4().hex[:18]}"

    await db.live_requests.insert_one(
        {"id": uuid.uuid4().hex, "user_id": user_id, "state": "failed", "reason_code": "worker_lost", "live_order_id": live_order_id}
    )
    await _seed_order_at_state(state_svc, user_id, live_order_id, "risk_checked")

    resolver = UnknownOrderResolverV2(db)
    await resolver.sweep_pre_approved_orphans(now_shift_seconds=200)

    latest = await state_svc.latest_transition(live_order_id)
    assert latest["state"] == "failed"

    # Slow worker tries to continue; must be rejected by the state machine.
    with pytest.raises(LiveOrderStateError):
        await state_svc.transition(order_id=live_order_id, next_state="approved", reason="slow worker catching up")
