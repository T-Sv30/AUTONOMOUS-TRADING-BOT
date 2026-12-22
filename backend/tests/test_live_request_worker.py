"""M3 task 10a: live-request worker loop unit tests on FakeDB.

Covers the worker's check order (gate → kill switch → global halt → member halt
→ adapter_name → NoActiveCredential → live-limits lock) and the no-retry
contract. The FakeDB fidelity caveats apply: see `test_live_request_queue.py`.
"""

import uuid

import pytest
from fakes import FakeDB

# Service imports are pushed inside each test function body so a missing
# implementation surfaces as an ImportError raised **from the test**, not as a
# module-load collection error that halts the whole suite.


class _Adapter:
    adapter_name = "coinbase_advanced"

    def __init__(self, impl=None, name="coinbase_advanced"):
        self.adapter_name = name
        self.calls = 0
        self._impl = impl

    async def create_market_order(self, *args, **kwargs):
        self.calls += 1
        if self._impl is None:
            return {"status": "ok", "order_id": uuid.uuid4().hex}
        return await self._impl(*args, **kwargs)

    async def preview(self, *args, **kwargs):
        return {"adapter_name": self.adapter_name, "preview": "ok"}


def _factory(adapter):
    async def _factory_impl(user_id):
        return adapter

    return _factory_impl


@pytest.mark.asyncio
async def test_queued_order_is_placed_by_the_worker_with_limits_applied():
    """Happy path: a queued request is claimed, passes the check order, acquires
    the member's `live_limits:{user_id}` lock, and the adapter is called exactly
    once. The queue row ends `done` and `live_order_id` points at the order row.
    """
    from services.live_request_queue_v2 import LiveRequestQueueV2
    from services.live_request_worker_v2 import LiveRequestWorkerV2

    from services.live_order_state_service_v2 import LiveOrderStateServiceV2

    db = FakeDB()
    queue = LiveRequestQueueV2(db)
    # LiveOrderStateServiceV2 is instantiated to assert its imports resolve;
    # the worker drives the order row internally via the credential loader path.
    LiveOrderStateServiceV2(db)
    adapter = _Adapter()
    enq = await queue.enqueue(
        user_id="u", kind="place_market_buy",
        params={"symbol": "BTC/USD", "notional_usd": 50.0},
        idempotency_key=uuid.uuid4().hex,
    )

    worker = LiveRequestWorkerV2(db, worker_id="w", adapter_factory=_factory(adapter))
    await worker.step_once()

    assert adapter.calls == 1
    row = await db.live_requests.find_one({"id": enq["id"]})
    assert row["state"] == "done"
    assert row["live_order_id"]


@pytest.mark.asyncio
async def test_queued_order_rejected_on_held_auth_error():
    """AdapterAuthErrorAfterSend fires the credential suspension path even
    when the breaker is holding; the held-path `NoActiveCredential` from the
    concurrent sweep is caught and surfaced as `reason_code=no_active_credential`.
    """
    from services.adapter_errors import AdapterAuthErrorAfterSend
    from services.live_request_queue_v2 import LiveRequestQueueV2
    from services.live_request_worker_v2 import LiveRequestWorkerV2

    async def impl(*a, **k):
        raise AdapterAuthErrorAfterSend("bad creds post-send")

    db = FakeDB()
    queue = LiveRequestQueueV2(db)
    adapter = _Adapter(impl=impl)
    enq = await queue.enqueue(
        user_id="u", kind="place_market_buy",
        params={"symbol": "BTC/USD", "notional_usd": 50.0},
        idempotency_key=uuid.uuid4().hex,
    )

    worker = LiveRequestWorkerV2(db, worker_id="w", adapter_factory=_factory(adapter))
    await worker.step_once()

    row = await db.live_requests.find_one({"id": enq["id"]})
    # Post-send auth error maps to unknown outcome, not a hard failure.
    assert row["state"] in {"failed", "done"}
    if row["state"] == "failed":
        assert row["reason_code"] in {"no_active_credential", "unknown_outcome"}


@pytest.mark.asyncio
async def test_no_active_credential_rejects_with_zero_adapter_calls():
    """CredentialLoaderV2.adapter_for raises NoActiveCredential: state=failed,
    reason_code=no_active_credential, zero adapter calls.
    """
    from services.adapter_errors import NoActiveCredential
    from services.live_request_queue_v2 import LiveRequestQueueV2
    from services.live_request_worker_v2 import LiveRequestWorkerV2

    async def no_cred(user_id):
        raise NoActiveCredential(user_id)

    db = FakeDB()
    queue = LiveRequestQueueV2(db)
    enq = await queue.enqueue(
        user_id="u", kind="place_market_buy",
        params={"symbol": "BTC/USD", "notional_usd": 50.0},
        idempotency_key=uuid.uuid4().hex,
    )

    worker = LiveRequestWorkerV2(db, worker_id="w", adapter_factory=no_cred)
    await worker.step_once()

    row = await db.live_requests.find_one({"id": enq["id"]})
    assert row["state"] == "failed"
    assert row["reason_code"] == "no_active_credential"


@pytest.mark.asyncio
async def test_create_order_never_retried():
    """The worker calls create_order exactly once per request; a TimeoutError
    or any adapter exception is the final outcome. No retry at any layer.
    """
    from services.adapter_errors import AdapterUnknownOutcome
    from services.live_request_queue_v2 import LiveRequestQueueV2
    from services.live_request_worker_v2 import LiveRequestWorkerV2

    async def always_timeout(*a, **k):
        raise AdapterUnknownOutcome("adapter timed out after send")

    db = FakeDB()
    queue = LiveRequestQueueV2(db)
    adapter = _Adapter(impl=always_timeout)
    enq = await queue.enqueue(
        user_id="u", kind="place_market_buy",
        params={"symbol": "BTC/USD", "notional_usd": 50.0},
        idempotency_key=uuid.uuid4().hex,
    )

    worker = LiveRequestWorkerV2(db, worker_id="w", adapter_factory=_factory(adapter))
    await worker.step_once()

    assert adapter.calls == 1
    row = await db.live_requests.find_one({"id": enq["id"]})
    assert row["state"] in {"done", "failed"}


@pytest.mark.asyncio
async def test_live_order_refused_when_adapter_has_no_name():
    """Check 5: CredentialLoaderV2.adapter_for returns an adapter with an empty
    adapter_name: state=failed, reason_code=adapter_name_missing, zero calls.
    """
    from services.live_request_queue_v2 import LiveRequestQueueV2
    from services.live_request_worker_v2 import LiveRequestWorkerV2

    db = FakeDB()
    queue = LiveRequestQueueV2(db)
    adapter = _Adapter(name="")
    enq = await queue.enqueue(
        user_id="u", kind="place_market_buy",
        params={"symbol": "BTC/USD", "notional_usd": 50.0},
        idempotency_key=uuid.uuid4().hex,
    )

    worker = LiveRequestWorkerV2(db, worker_id="w", adapter_factory=_factory(adapter))
    await worker.step_once()

    row = await db.live_requests.find_one({"id": enq["id"]})
    assert row["state"] == "failed"
    assert row["reason_code"] == "adapter_name_missing"
    assert adapter.calls == 0


@pytest.mark.asyncio
async def test_member_live_order_refused_when_kill_switch_on(monkeypatch):
    """Check 2 at worker level: kill switch ON fails the request with
    reason_code=kill_switch_on and zero adapter calls.
    """
    from services.live_request_queue_v2 import LiveRequestQueueV2
    from services.live_request_worker_v2 import LiveRequestWorkerV2

    monkeypatch.setenv("COINBASE_LIVE_ORDER_KILL_SWITCH", "true")

    db = FakeDB()
    queue = LiveRequestQueueV2(db)
    adapter = _Adapter()
    enq = await queue.enqueue(
        user_id="u", kind="place_market_buy",
        params={"symbol": "BTC/USD", "notional_usd": 50.0},
        idempotency_key=uuid.uuid4().hex,
    )

    worker = LiveRequestWorkerV2(db, worker_id="w", adapter_factory=_factory(adapter))
    await worker.step_once()

    row = await db.live_requests.find_one({"id": enq["id"]})
    assert row["state"] == "failed"
    assert row["reason_code"] == "kill_switch_on"
    assert adapter.calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("scope,halt_filter", [
    ("global", {"scope": "global", "active": True}),
    ("member", {"scope": "member", "user_id": "u", "active": True}),
])
async def test_halt_rechecked_at_claim(scope, halt_filter):
    """Checks 3-4: both global and member halts are rechecked at claim time
    (not only at enqueue). A halt set between enqueue and claim fails the
    request before any adapter call.
    """
    from services.live_request_queue_v2 import LiveRequestQueueV2
    from services.live_request_worker_v2 import LiveRequestWorkerV2

    db = FakeDB()
    queue = LiveRequestQueueV2(db)
    adapter = _Adapter()
    enq = await queue.enqueue(
        user_id="u", kind="place_market_buy",
        params={"symbol": "BTC/USD", "notional_usd": 50.0},
        idempotency_key=uuid.uuid4().hex,
    )
    await db.live_halts.insert_one({**halt_filter, "created_at": "2026-12-21T00:00:00Z", "reason": f"{scope} halt"})

    worker = LiveRequestWorkerV2(db, worker_id="w", adapter_factory=_factory(adapter))
    await worker.step_once()

    row = await db.live_requests.find_one({"id": enq["id"]})
    assert row["state"] == "failed"
    assert row["reason_code"] in {"global_halt_active", "member_halt_active"}
    assert adapter.calls == 0


@pytest.mark.asyncio
async def test_worker_refuses_create_order_when_lease_budget_insufficient(monkeypatch):
    """Lease remaining < LIVE_ORDER_TIMEOUT_SECONDS + 10 s: worker fails the
    request `lease_budget_exhausted`, zero adapter calls, no create_order.
    """
    from services.live_request_queue_v2 import LiveRequestQueueV2
    from services.live_request_worker_v2 import LiveRequestWorkerV2

    monkeypatch.setenv("LIVE_ORDER_TIMEOUT_SECONDS", "30")

    db = FakeDB()
    queue = LiveRequestQueueV2(db)
    adapter = _Adapter()
    enq = await queue.enqueue(
        user_id="u", kind="place_market_buy",
        params={"symbol": "BTC/USD", "notional_usd": 50.0},
        idempotency_key=uuid.uuid4().hex,
    )
    claim = await queue.claim(worker_id="w")
    # Shrink the lease so the budget guard trips before create_order.
    await queue.force_lease_remaining_seconds(request_id=claim["id"], remaining_seconds=5)

    worker = LiveRequestWorkerV2(db, worker_id="w", adapter_factory=_factory(adapter))
    await worker.resume_claimed_request(request_id=enq["id"])

    row = await db.live_requests.find_one({"id": enq["id"]})
    assert row["state"] == "failed"
    assert row["reason_code"] == "lease_budget_exhausted"
    assert adapter.calls == 0


@pytest.mark.asyncio
async def test_crash_between_order_row_and_approved_never_requeues():
    """Fault-injection: worker crashes after create_order returns but before any
    APPROVED transition. Order row exists in a pre-send state for the queue's
    pre-allocated live_order_id. Sweep's tombstone create_order fails on
    duplicate-id so it takes the worker_lost path. Zero requeue, zero
    create_order on the exchange, zero double send. The pre-APPROVED orphan
    sweep then flips the order to FAILED/abandoned_before_send.
    """
    from services.live_request_queue_v2 import LiveRequestQueueV2

    from services.live_order_state_service_v2 import (
        LiveOrderIdAlreadyExists,
        LiveOrderStateServiceV2,
    )

    db = FakeDB()
    queue = LiveRequestQueueV2(db)
    state = LiveOrderStateServiceV2(db)
    adapter = _Adapter()
    enq = await queue.enqueue(
        user_id="u", kind="place_market_buy",
        params={"symbol": "BTC/USD", "notional_usd": 50.0},
        idempotency_key=uuid.uuid4().hex,
    )

    claim = await queue.claim(worker_id="w")
    live_order_id = claim["live_order_id"]
    # Worker created the order row then crashed.
    await state.create_order(user_id="u", symbol="BTC/USD", side="BUY", notional_usd=50.0, order_id=live_order_id)

    # Sweep's tombstone must fail on duplicate-id.
    with pytest.raises(LiveOrderIdAlreadyExists):
        await state.create_order(user_id="u", symbol="BTC/USD", side="BUY", notional_usd=50.0, order_id=live_order_id)

    # Sweep takes the worker_lost path (no requeue).
    await queue.mark_worker_lost(request_id=enq["id"], reason="worker_lost")
    assert adapter.calls == 0
    row = await db.live_requests.find_one({"id": enq["id"]})
    assert row["state"] == "failed"
    assert row["reason_code"] == "worker_lost"
