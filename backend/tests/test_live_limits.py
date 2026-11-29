"""M3 task 2: daily loss, daily notional, open exposure, orders-per-day and open-order limits gate every live order.

The limits module is imported inside each test so that, before it exists, every test fails on its own.
"""

import asyncio
from datetime import UTC, datetime

import pytest
from fakes import FakeDB
from test_bot_config_validation import signed_up_client
from test_live_fill_recorder import FILLED_BUY
from test_live_unknown_outcome_v2 import TIMEOUT, FakeExchange, FakeResponse, build_service, place_buy
from test_live_unknown_outcome_v2 import USER as SERVICE_USER

from app_state import db as mongo_db
from services.coinbase_live_execution_adapter_v2 import CoinbaseLiveExecutionError
from services.live_approval_challenge_service_v2 import LiveApprovalChallengeServiceV2
from services.live_manual_order_lifecycle_service_v2 import LiveManualOrderLifecycleServiceV2
from services.live_order_state_service_v2 import LiveOrderStateServiceV2
from services.live_pre_submit_safety_service_v2 import LivePreSubmitSafetyServiceV2
from services.live_trading_gate_v2 import LiveTradingGateConfig, LiveTradingGateV2
from services.live_trading_service_v2 import LiveTradingServiceV2
from services.mongo_indexes_v2 import MongoIndexServiceV2

USER = "limits-user"
NOW = datetime(2026, 11, 29, 15, 0, tzinfo=UTC)
TODAY = "2026-11-29T10:00:00+00:00"
YESTERDAY = "2026-11-28T10:00:00+00:00"
NEXT_MIDNIGHT = "2026-11-30T00:00:00+00:00"
LIMIT_ENV = [
    "LIVE_MAX_DAILY_LOSS_USD",
    "LIVE_MAX_DAILY_NOTIONAL_USD",
    "LIVE_MAX_OPEN_EXPOSURE_USD",
    "LIVE_MAX_ORDERS_PER_DAY",
    "LIVE_MAX_OPEN_ORDERS",
]


@pytest.fixture(autouse=True)
def default_caps(monkeypatch):
    for name in LIMIT_ENV:
        monkeypatch.delenv(name, raising=False)


def bids(prices: dict[str, float] | None = None, delay: float = 0.0):
    async def bid_for(symbol: str) -> float:
        if delay:
            await asyncio.sleep(delay)
        return (prices or {})[symbol]

    return bid_for


def seed_entry(db, event_type: str, *, user_id: str = USER, symbol: str = "BTC-USD", created_at: str = TODAY, **fields):
    db.ledger_entries.docs.append(
        {
            "book": "live",
            "user_id": user_id,
            "event_type": event_type,
            "symbol": symbol,
            "exchange": "coinbase_exchange_v2",
            "trade_id": f"t-{len(db.ledger_entries.docs)}",
            "client_order_id": None,
            "amount_usd": 0.0,
            "fee_usd": 0.0,
            "realized_pnl": 0.0,
            "cash_delta": 0.0,
            "base_delta": 0.0,
            "cost_basis_delta": 0.0,
            "metadata": {},
            "created_at": created_at,
            **fields,
        }
    )


def seed_position(db, cost_basis: float, price: float, **fields):
    seed_entry(db, "BUY_FILL", amount_usd=cost_basis, price=price, base_delta=round(cost_basis / price, 12), cost_basis_delta=cost_basis, cash_delta=-cost_basis, **fields)


def seed_realized_loss(db, loss: float, created_at: str = TODAY):
    # The SELL_FILL carries the trade's realized P&L and the REALIZED_PNL entry repeats it; counting both would double it.
    seed_entry(db, "SELL_FILL", realized_pnl=-loss, created_at=created_at)
    seed_entry(db, "REALIZED_PNL", realized_pnl=-loss, amount_usd=-loss, created_at=created_at)


FILL_STATES = {"filled", "reconciliation_pending", "reconciled"}
OUTCOME_PATHS = {
    "failed": ["failed"],
    "rejected": ["gate_checked", "risk_checked", "approved", "submitted", "rejected"],
    "filled": ["gate_checked", "risk_checked", "approved", "submitted", "acknowledged", "filled", "reconciliation_pending", "reconciled"],
    "submit_unknown": ["gate_checked", "risk_checked", "approved", "submit_unknown"],
}


async def seed_order(db, outcome: str, *, notional: float = 1.0, dry_run: bool = False, book_fill: bool = True) -> dict:
    states = LiveOrderStateServiceV2(db)
    client_order_id = f"client-{len(db.live_order_transitions.docs)}"
    order = await states.create_order(
        user_id=USER, symbol="BTC-USD", side="BUY", notional_usd=notional, client_order_id=client_order_id, metadata={"dry_run": dry_run}
    )
    exchange_order = {"status": "filled", "base_units": 0.0001, "notional_usd": notional, "client_order_id": client_order_id}
    for state in OUTCOME_PATHS[outcome]:
        metadata = {"order": exchange_order} if state in FILL_STATES else {}
        await states.transition(order_id=order["order_id"], next_state=state, reason="seeded", metadata=metadata)
    if outcome == "filled" and book_fill:
        seed_position(db, notional, 10000.0, client_order_id=client_order_id, created_at=datetime.now(UTC).isoformat())
    return order


def user_halts(db, user_id: str = USER):
    return [halt for halt in db.live_halts.docs if halt.get("user_id") == user_id and halt.get("active")]


@pytest.mark.asyncio
async def test_cumulative_loss_limit_refuses_the_next_order_and_halts_until_utc_midnight():
    from services.live_limits_v2 import LiveLimitsServiceV2

    db = FakeDB()
    limits = LiveLimitsServiceV2(db, bids())
    safety = LivePreSubmitSafetyServiceV2(db)
    seed_realized_loss(db, 6.0)
    seed_realized_loss(db, 20.0, created_at=YESTERDAY)  # yesterday's loss does not count today

    first = await limits.check(USER, "BTC-USD", "BUY", 5.0, NOW)
    assert first.allowed, first
    assert first.usage.daily_loss_usd == 6.0

    seed_realized_loss(db, 4.5, created_at="2026-11-29T12:00:00+00:00")
    refused = await limits.check(USER, "BTC-USD", "BUY", 5.0, NOW)

    assert refused.allowed is False
    assert refused.breached == ["daily_loss"]
    assert refused.usage.realized_pnl_usd == -10.5
    assert refused.usage.daily_loss_usd == 10.5
    assert refused.usage.day_start == "2026-11-29T00:00:00+00:00"
    halts = user_halts(db)
    assert len(halts) == 1
    assert halts[0]["scope"] == "user"
    assert halts[0]["expires_at"] == NEXT_MIDNIGHT
    assert await safety.halt_record(USER, now=NOW) is not None
    assert any(audit["status"] == "live_limit_breached" and audit["breached"] == ["daily_loss"] for audit in db.live_order_audits.docs)
    assert any(alert["type"] == "live_limit_breached" and alert["user_id"] == USER for alert in db.alerts.docs)

    again = await limits.check(USER, "BTC-USD", "BUY", 5.0, NOW)
    assert again.breached == ["daily_loss"]
    assert len(user_halts(db)) == 1  # one halt per day, not one per refused order

    next_day = datetime(2026, 11, 30, 9, 0, tzinfo=UTC)
    assert await safety.halt_record(USER, now=next_day) is None
    allowed = await limits.check(USER, "BTC-USD", "BUY", 5.0, next_day)
    assert allowed.allowed, allowed
    assert allowed.usage.daily_loss_usd == 0.0


@pytest.mark.asyncio
async def test_only_a_halt_whose_expiry_has_passed_is_released():
    db = FakeDB()
    safety = LivePreSubmitSafetyServiceV2(db)
    await safety.create_halt(user_id=USER, scope="user", reason="daily", expires_at=NEXT_MIDNIGHT)

    assert (await safety.halt_record(USER, now=datetime(2026, 11, 29, 23, 59, 59, 999999, tzinfo=UTC)))["reason"] == "daily"
    assert await safety.halt_record(USER, now=datetime(2026, 11, 30, 0, 0, tzinfo=UTC)) is None

    await safety.create_halt(user_id=USER, scope="user", reason="no expiry")
    assert (await safety.halt_record(USER, now=datetime(2030, 1, 1, tzinfo=UTC)))["reason"] == "no expiry"
    blocked = await safety.safe_check(USER)
    assert blocked["allowed"] is False


@pytest.mark.asyncio
async def test_expired_halt_is_released_in_mongo_too():
    """The expiry comparison runs in the database query, so check it against real Mongo string ordering."""
    safety = LivePreSubmitSafetyServiceV2(mongo_db)
    user_id = f"limits-mongo-{datetime.now(UTC).timestamp()}"
    try:
        await safety.create_halt(user_id=user_id, scope="user", reason="daily", expires_at=NEXT_MIDNIGHT)
        assert await safety.halt_record(user_id, now=datetime(2026, 11, 29, 23, 59, 59, 5, tzinfo=UTC)) is not None
        assert await safety.halt_record(user_id, now=datetime(2026, 11, 30, 0, 0, 0, 1, tzinfo=UTC)) is None
    finally:
        await mongo_db.live_halts.delete_many({"user_id": user_id})


@pytest.mark.asyncio
async def test_unrealized_loss_counts(monkeypatch):
    from services.live_limits_v2 import LiveLimitsServiceV2

    monkeypatch.setenv("LIVE_MAX_DAILY_LOSS_USD", "0.05")
    db = FakeDB()
    seed_position(db, 1.0, 100.0, created_at=YESTERDAY)
    limits = LiveLimitsServiceV2(db, bids({"BTC-USD": 90.0}))

    decision = await limits.check(USER, "BTC-USD", "BUY", 1.0, NOW)

    assert decision.allowed is False
    assert decision.breached == ["daily_loss"]
    assert decision.usage.realized_pnl_usd == 0.0
    assert decision.usage.unrealized_pnl_usd == pytest.approx(-0.1)
    assert decision.usage.daily_loss_usd == pytest.approx(0.1)


@pytest.mark.asyncio
async def test_a_quote_currency_buy_fee_today_counts_as_a_loss_and_a_base_currency_fee_is_not_counted_twice():
    from services.live_limits_v2 import LiveLimitsServiceV2

    db = FakeDB()
    usd_fee = {"order": {"fill": {"fee_currency": "USD"}}}
    eth_fee = {"order": {"fill": {"fee_currency": "ETH"}}}
    seed_position(db, 10.0, 100.0, fee_usd=0.25, metadata=usd_fee)
    # A base-currency fee already shrank the units, so it shows in the mark against the full cost basis.
    seed_entry(db, "BUY_FILL", symbol="ETH-USD", amount_usd=10.0, price=100.0, base_delta=0.099, cost_basis_delta=10.0, fee_usd=0.1, metadata=eth_fee)
    limits = LiveLimitsServiceV2(db, bids({"BTC-USD": 100.0, "ETH-USD": 100.0}))

    usage = await limits.usage(USER, NOW)

    assert usage.realized_pnl_usd == pytest.approx(-0.25)
    assert usage.unrealized_pnl_usd == pytest.approx(-0.1)
    assert usage.daily_loss_usd == pytest.approx(0.35)


@pytest.mark.asyncio
async def test_open_exposure_includes_the_new_order():
    from services.live_limits_v2 import LiveLimitsServiceV2

    db = FakeDB()
    seed_position(db, 45.0, 50000.0, created_at=YESTERDAY)
    limits = LiveLimitsServiceV2(db, bids({"BTC-USD": 50000.0}))

    buy = await limits.check(USER, "BTC-USD", "BUY", 10.0, NOW)
    sell = await limits.check(USER, "BTC-USD", "SELL", 10.0, NOW)

    assert buy.allowed is False
    assert buy.breached == ["open_exposure"]
    assert buy.usage.open_exposure_usd == 45.0
    assert sell.allowed, sell


@pytest.mark.asyncio
async def test_daily_notional_counts_todays_fills_and_the_new_order():
    from services.live_limits_v2 import LiveLimitsServiceV2

    db = FakeDB()
    seed_entry(db, "SELL_FILL", amount_usd=45.0)
    seed_entry(db, "SELL_FILL", amount_usd=45.0, created_at=YESTERDAY)
    limits = LiveLimitsServiceV2(db, bids())

    refused = await limits.check(USER, "BTC-USD", "SELL", 6.0, NOW)
    allowed = await limits.check(USER, "BTC-USD", "SELL", 5.0, NOW)

    assert refused.breached == ["daily_notional"]
    assert refused.usage.daily_notional_usd == 45.0
    assert allowed.allowed, allowed


@pytest.mark.asyncio
async def test_orders_per_day_counts_every_outcome():
    from services.live_limits_v2 import LiveLimitsServiceV2

    db = FakeDB()
    limits = LiveLimitsServiceV2(db, bids({"BTC-USD": 10000.0}))
    for outcome, count in (("rejected", 7), ("failed", 7), ("filled", 5)):
        for _ in range(count):
            await seed_order(db, outcome)
    await seed_order(db, "failed", dry_run=True)  # a preview never reaches the exchange and is not counted

    twentieth = await limits.check(USER, "BTC-USD", "BUY", 1.0, datetime.now(UTC))
    assert twentieth.allowed, twentieth
    assert twentieth.usage.orders_today == 19

    await seed_order(db, "filled")
    twenty_first = await limits.check(USER, "BTC-USD", "BUY", 1.0, datetime.now(UTC))

    assert twenty_first.allowed is False
    assert twenty_first.breached == ["orders_per_day"]
    assert twenty_first.usage.orders_today == 20
    assert twenty_first.usage.open_orders == 0


@pytest.mark.asyncio
async def test_submit_unknown_counts_as_open():
    from services.live_limits_v2 import LiveLimitsServiceV2

    db = FakeDB()
    await seed_order(db, "submit_unknown", notional=5.0)
    limits = LiveLimitsServiceV2(db, bids())

    decision = await limits.check(USER, "BTC-USD", "BUY", 1.0, datetime.now(UTC))

    assert decision.usage.open_orders == 1
    assert decision.allowed is False
    assert "open_orders" in decision.breached
    # It may still fill, so its notional counts as exposure and as today's notional.
    assert decision.usage.open_exposure_usd == 5.0
    assert decision.usage.daily_notional_usd == 5.0


@pytest.mark.asyncio
async def test_member_cannot_raise_a_limit_above_the_operator_cap():
    from services.live_limits_v2 import LiveLimits

    async with signed_up_client() as (client, user_id, headers):
        raised = await client.post("/api/bot-config", headers=headers, json={"live_max_daily_loss_usd": 50})
        assert raised.status_code == 400, raised.text
        assert "live_max_daily_loss_usd" in raised.text
        stored = await mongo_db.bot_configs.find_one({"user_id": user_id}, {"_id": 0}) or {}
        assert "live_max_daily_loss_usd" not in stored
        assert LiveLimits.effective(None, stored).max_daily_loss_usd == 10.0

        lowered = await client.post("/api/bot-config", headers=headers, json={"live_max_daily_loss_usd": 4, "live_max_open_orders": 1})
        assert lowered.status_code == 200, lowered.text
        stored = await mongo_db.bot_configs.find_one({"user_id": user_id}, {"_id": 0})
        effective = LiveLimits.effective(None, stored)
        assert effective.max_daily_loss_usd == 4.0
        assert effective.max_open_orders == 1

    # A value stored above the cap some other way is clamped, never trusted.
    clamped = LiveLimits.effective(None, {"live_max_daily_notional_usd": 500, "live_max_orders_per_day": 1000})
    assert clamped.max_daily_notional_usd == 50.0
    assert clamped.max_orders_per_day == 20


@pytest.mark.asyncio
async def test_usage_failure_fails_closed():
    from services.live_limits_v2 import LiveLimitsServiceV2

    async def bid_down(symbol):
        raise ConnectionError("ticker unavailable")

    db = FakeDB()
    seed_position(db, 5.0, 100.0, created_at=YESTERDAY)
    decision = await LiveLimitsServiceV2(db, bid_down).check(USER, "BTC-USD", "BUY", 1.0, NOW)

    assert decision.allowed is False
    assert decision.breached == ["usage_unavailable"]
    assert any(audit["status"] == "live_limit_breached" and audit["breached"] == ["usage_unavailable"] for audit in db.live_order_audits.docs)
    assert any(alert["type"] == "live_limit_breached" for alert in db.alerts.docs)


@pytest.mark.asyncio
async def test_missing_bid_fails_closed():
    from services.live_limits_v2 import LiveLimitsServiceV2

    db = FakeDB()
    seed_position(db, 5.0, 100.0, created_at=YESTERDAY)
    decision = await LiveLimitsServiceV2(db, bids({"BTC-USD": 0.0})).check(USER, "BTC-USD", "BUY", 1.0, NOW)

    assert decision.breached == ["usage_unavailable"]


@pytest.mark.asyncio
async def test_unbooked_fill_fails_closed():
    from services.live_limits_v2 import LiveLimitsServiceV2

    db = FakeDB()
    order = await seed_order(db, "filled", book_fill=False)
    limits = LiveLimitsServiceV2(db, bids({"BTC-USD": 10000.0}))

    unbooked = await limits.check(USER, "BTC-USD", "BUY", 1.0, datetime.now(UTC))
    assert unbooked.allowed is False
    assert unbooked.breached == ["usage_unavailable"]

    seed_position(db, 1.0, 10000.0, client_order_id=order["client_order_id"], created_at=datetime.now(UTC).isoformat())
    booked = await limits.check(USER, "BTC-USD", "BUY", 1.0, datetime.now(UTC))
    assert booked.allowed, booked


@pytest.mark.asyncio
async def test_concurrent_orders_cannot_both_use_the_last_headroom(monkeypatch):
    from services.live_limits_v2 import LiveLimitsServiceV2

    monkeypatch.setenv("LIVE_MAX_OPEN_ORDERS", "5")  # so exposure, not the open-order count, is what is left to share
    db = FakeDB()
    await MongoIndexServiceV2(db).ensure_indexes()  # the unique lock key, as in Mongo
    seed_position(db, 35.0, 50000.0, created_at=YESTERDAY)
    # The slow bid makes the two checks interleave unless the lock keeps them apart.
    limits = LiveLimitsServiceV2(db, bids({"BTC-USD": 50000.0}, delay=0.01))
    lifecycle = LiveManualOrderLifecycleServiceV2(db)
    states = LiveOrderStateServiceV2(db)

    async def order(n: int) -> dict:
        created = await states.create_order(user_id=USER, symbol="BTC-USD", side="BUY", notional_usd=10.0, client_order_id=f"race-{n}")
        await states.transition(order_id=created["order_id"], next_state="gate_checked", reason="gate")
        lock = await limits.acquire_lock(USER)
        try:
            decision = await lifecycle.risk_checked(
                user_id=USER,
                symbol="BTC-USD",
                side="BUY",
                notional_usd=10.0,
                user_config={"live_max_open_orders": 5},
                live_order_id=created["order_id"],
                dry_run=False,
                limits=limits,
                limits_lock=lock,
            )
            if decision["decision"] == "allow":
                await states.transition(order_id=created["order_id"], next_state="approved", reason="approved")
                await states.transition(order_id=created["order_id"], next_state="submitted", reason="sent")
            return decision
        finally:
            await limits.release_lock(lock)

    first, second = await asyncio.gather(order(1), order(2))

    decisions = sorted(decision["decision"] for decision in (first, second))
    assert decisions == ["allow", "block"], (first, second)
    loser = first if first["decision"] == "block" else second
    assert loser["metadata"]["live_limits"]["breached"] == ["open_exposure"]
    assert db.execution_locks.docs == []


class LockSpyAdapter:
    adapter_name = "coinbase_exchange_v2"

    def __init__(self, db):
        self.db = db
        self.locks_during_submit = []

    async def place_market_buy(self, symbol, notional_usd, client_order_id=None, dry_run=False):
        self.locks_during_submit.append([doc["key"] for doc in self.db.execution_locks.docs])
        return {"success": True, "status": "submitted", "symbol": symbol, "side": "BUY", "client_order_id": client_order_id}


@pytest.mark.asyncio
async def test_a_live_order_holds_the_limits_lock_through_submit(monkeypatch):
    monkeypatch.setenv("TRADING_MODE", "live-trading")
    db = FakeDB()
    db.bot_configs.docs.append({"user_id": USER, "live_trading_enabled": True})
    db.live_readonly_reports.docs.append({"user_id": USER, "checked_at": datetime.now(UTC).isoformat(), "status": "ok"})
    adapter = LockSpyAdapter(db)
    gate = LiveTradingGateV2(LiveTradingGateConfig(live_trading_enabled=True, execution_adapter="coinbase_exchange_v2", signed_approval_required=True))
    service = LiveTradingServiceV2(db, adapter=adapter, gate=gate, bid_for=bids())
    challenge = await LiveApprovalChallengeServiceV2(db).create_challenge(user_id=USER, side="BUY", symbol="BTC-USD", notional_usd=10.0)

    result = await service.place_market_buy(USER, "BTC-USD", 10.0, approval_token=challenge["approval_token"], dry_run=False)

    assert result["status"] == "submitted", result
    assert adapter.locks_during_submit == [[f"live_limits:{USER}"]]
    assert db.execution_locks.docs == []


@pytest.mark.asyncio
async def test_a_busy_limits_lock_refuses_the_order(monkeypatch):
    exchange = FakeExchange(post_outcome=FakeResponse(200, FILLED_BUY))
    fake_db, service = build_service(monkeypatch, exchange)
    await MongoIndexServiceV2(fake_db).ensure_indexes()  # the unique lock key, as in Mongo
    service.limits.lock_wait_seconds = 0.05
    fake_db.execution_locks.docs.append({"key": f"live_limits:{SERVICE_USER}", "expires_at": "2999-01-01T00:00:00+00:00", "updated_at": "x"})

    result = await place_buy(fake_db, service)

    assert result["status"] == "blocked", result
    assert exchange.posts == []


@pytest.mark.asyncio
async def test_manual_live_order_is_blocked_by_limits(monkeypatch):
    exchange = FakeExchange(post_outcome=FakeResponse(200, FILLED_BUY))
    fake_db, service = build_service(monkeypatch, exchange)
    fake_db.bot_configs.docs[0]["live_max_daily_notional_usd"] = 5.0

    result = await place_buy(fake_db, service)

    assert result.get("status") == "blocked", result
    assert exchange.posts == []
    limit_check = next(check for check in result["risk_decision"]["checks"] if check["name"] == "live_limits")
    assert limit_check["passed"] is False
    assert result["risk_decision"]["metadata"]["live_limits"]["breached"] == ["daily_notional"]
    assert any(audit["status"] == "live_limit_breached" for audit in fake_db.live_order_audits.docs)


# --- Fix round 1: a reduce-only exit is not trapped by the daily loss limit or its halt ---------------------------
#
# A reduce-only sell is a SELL no larger than the member's open live position in the symbol minus their other open
# sells in it. It skips the daily_loss check and the daily-loss halt only; every other limit, halt, the kill switch,
# the live gate and the approval challenge still apply.

EXIT_PRICE = 50.0  # the bid: 0.01 BTC bought for 1 USD is now worth 0.50, a 0.50 USD loss over the 0.05 cap
POSITION_UNITS = 0.01


class SpyAdapter:
    adapter_name = "coinbase_exchange_v2"

    def __init__(self):
        self.calls = []

    async def place_market_buy(self, symbol, notional_usd, client_order_id=None, dry_run=False):
        self.calls.append(("BUY", symbol, notional_usd))
        return {"success": True, "status": "submitted", "symbol": symbol, "side": "BUY", "client_order_id": client_order_id}

    async def place_market_sell(self, symbol, base_units, client_order_id=None, dry_run=False):
        self.calls.append(("SELL", symbol, base_units))
        return {"success": True, "status": "submitted", "symbol": symbol, "side": "SELL", "client_order_id": client_order_id}


def losing_position_db(monkeypatch, user_id: str = USER) -> FakeDB:
    monkeypatch.setenv("TRADING_MODE", "live-trading")
    monkeypatch.setenv("LIVE_MAX_DAILY_LOSS_USD", "0.05")
    db = FakeDB()
    db.bot_configs.docs.append({"user_id": user_id, "live_trading_enabled": True})
    db.live_readonly_reports.docs.append({"user_id": user_id, "checked_at": datetime.now(UTC).isoformat(), "status": "ok"})
    seed_position(db, 1.0, 100.0, user_id=user_id, created_at=YESTERDAY)
    return db


def spy_service(db, adapter=None, bid: float = EXIT_PRICE):
    gate = LiveTradingGateV2(LiveTradingGateConfig(live_trading_enabled=True, execution_adapter="coinbase_exchange_v2", signed_approval_required=True))
    return LiveTradingServiceV2(db, adapter=adapter or SpyAdapter(), gate=gate, bid_for=bids({"BTC-USD": bid}))


async def daily_loss_halt(db, user_id: str = USER, created_by: str = "live_limits"):
    from services.live_limits_v2 import DAILY_LOSS_HALT_REASON, next_day_start

    return await LivePreSubmitSafetyServiceV2(db).create_halt(
        user_id=user_id, scope="user", reason=DAILY_LOSS_HALT_REASON, created_by=created_by, expires_at=next_day_start(datetime.now(UTC)).isoformat()
    )


async def place_sell(db, service, units: float, user_id: str = USER):
    challenge = await LiveApprovalChallengeServiceV2(db).create_challenge(user_id=user_id, side="SELL", symbol="BTC-USD", base_units=units, reference_price=EXIT_PRICE)
    try:
        return await service.place_market_sell(user_id, "BTC-USD", units, EXIT_PRICE, approval_token=challenge["approval_token"], dry_run=False)
    except Exception as exc:  # noqa: BLE001 - keep going so the assertions show where the order ended
        return {"raised": exc}


async def seed_open_sell(db, units: float, state_path=("gate_checked", "risk_checked", "approved", "submitted")) -> dict:
    states = LiveOrderStateServiceV2(db)
    order = await states.create_order(
        user_id=USER, symbol="BTC-USD", side="SELL", notional_usd=round(units * EXIT_PRICE, 8), base_units=units, client_order_id=f"sell-{len(db.live_order_transitions.docs)}"
    )
    for state in state_path:
        await states.transition(order_id=order["order_id"], next_state=state, reason="seeded")
    return order


@pytest.mark.asyncio
async def test_reduce_only_sell_passes_daily_loss_breach(monkeypatch):
    from services.live_limits_v2 import LiveLimitsServiceV2

    db = losing_position_db(monkeypatch)
    limits = LiveLimitsServiceV2(db, bids({"BTC-USD": EXIT_PRICE}))

    buy = await limits.check(USER, "BTC-USD", "BUY", 0.5, NOW)
    assert buy.breached == ["daily_loss"]
    db.live_halts.docs.clear()

    exit_all = await limits.check(USER, "BTC-USD", "SELL", POSITION_UNITS * EXIT_PRICE, NOW, base_units=POSITION_UNITS)

    assert exit_all.allowed, exit_all
    assert exit_all.breached == []
    assert exit_all.reduce_only_exit is True
    assert exit_all.usage.daily_loss_usd == pytest.approx(0.5)
    assert exit_all.to_dict()["reduce_only_exit"] is True
    assert user_halts(db) == []  # the exit itself does not halt the member
    assert any(audit.get("reduce_only_exit") is True and audit.get("user_id") == USER for audit in db.live_order_audits.docs)

    # The other limits still apply to a reduce-only sell.
    monkeypatch.setenv("LIVE_MAX_DAILY_NOTIONAL_USD", "1")
    seed_entry(db, "SELL_FILL", amount_usd=0.9, created_at=TODAY)
    over_notional = await limits.check(USER, "BTC-USD", "SELL", 0.25, NOW, base_units=0.005)
    assert over_notional.allowed is False
    assert over_notional.breached == ["daily_notional"]


@pytest.mark.asyncio
async def test_reduce_only_sell_passes_daily_loss_halt(monkeypatch):
    db = losing_position_db(monkeypatch)
    await daily_loss_halt(db)
    adapter = SpyAdapter()
    service = spy_service(db, adapter)

    result = await place_sell(db, service, POSITION_UNITS)

    assert result.get("status") == "submitted", result
    assert adapter.calls == [("SELL", "BTC-USD", POSITION_UNITS)]
    assert result["risk_decision"]["metadata"]["live_limits"]["reduce_only_exit"] is True
    # The halt stays in force for everything else.
    assert len(user_halts(db)) == 1
    # The submitted sell is now unresolved, so leave it out to see the halt alone.
    safety = LivePreSubmitSafetyServiceV2(db)
    submitted = result["live_order_id"]
    assert (await safety.safe_check(USER, exclude_order_id=submitted))["allowed"] is False
    assert (await safety.safe_check(USER, exclude_order_id=submitted, reduce_only_exit=True))["allowed"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "halt",
    [
        {"scope": "global", "user_id": None, "reason": "operator emergency halt", "created_by": "admin"},
        {"scope": "user", "user_id": USER, "reason": "live ledger error live_order_x", "created_by": "live_trading_service"},
        # Only the limit's own halt is exempt: the same words written by an admin still block.
        {"scope": "user", "user_id": USER, "reason": "live daily loss limit reached", "created_by": "admin"},
    ],
    ids=["global_admin_halt", "ledger_booking_halt", "admin_halt_with_the_daily_loss_reason"],
)
async def test_reduce_only_sell_still_blocked_by_other_halts(monkeypatch, halt):
    db = losing_position_db(monkeypatch)
    await daily_loss_halt(db)
    await LivePreSubmitSafetyServiceV2(db).create_halt(**halt)
    adapter = SpyAdapter()
    service = spy_service(db, adapter)

    result = await place_sell(db, service, POSITION_UNITS)

    assert result.get("status") == "pre_submit_blocked", result
    assert adapter.calls == []
    assert (await LivePreSubmitSafetyServiceV2(db).safe_check(USER, reduce_only_exit=True))["allowed"] is False


@pytest.mark.asyncio
async def test_reduce_only_sell_still_blocked_by_the_kill_switch(monkeypatch):
    exchange = FakeExchange(post_outcome=FakeResponse(200, FILLED_BUY))
    fake_db, service = build_service(monkeypatch, exchange)
    monkeypatch.setenv("COINBASE_LIVE_ORDER_KILL_SWITCH", "true")
    monkeypatch.setenv("LIVE_MAX_DAILY_LOSS_USD", "0.05")
    seed_position(fake_db, 1.0, 100.0, user_id=SERVICE_USER, created_at=YESTERDAY)
    await daily_loss_halt(fake_db, user_id=SERVICE_USER)
    service.limits.bid_for = bids({"BTC-USD": EXIT_PRICE})

    result = await place_sell(fake_db, service, POSITION_UNITS, user_id=SERVICE_USER)

    assert exchange.posts == [], result
    assert isinstance(result.get("raised"), CoinbaseLiveExecutionError), result
    assert "COINBASE_LIVE_ORDER_KILL_SWITCH" in str(result["raised"])


@pytest.mark.asyncio
async def test_sell_larger_than_position_still_blocked_by_daily_loss(monkeypatch):
    from services.live_limits_v2 import LiveLimitsServiceV2

    db = losing_position_db(monkeypatch)
    limits = LiveLimitsServiceV2(db, bids({"BTC-USD": EXIT_PRICE}))

    too_big = await limits.check(USER, "BTC-USD", "SELL", 0.02 * EXIT_PRICE, NOW, base_units=0.02)

    assert too_big.allowed is False
    assert too_big.breached == ["daily_loss"]
    assert too_big.reduce_only_exit is False
    assert len(user_halts(db)) == 1

    adapter = SpyAdapter()
    result = await place_sell(db, spy_service(db, adapter), 0.02)
    assert result.get("status") in {"blocked", "pre_submit_blocked"}, result
    assert adapter.calls == []


@pytest.mark.asyncio
async def test_buy_still_blocked_during_daily_loss_halt(monkeypatch):
    db = losing_position_db(monkeypatch)
    await daily_loss_halt(db)
    adapter = SpyAdapter()
    # The price has recovered, so the loss is back under the cap: only the halt can stop the buy now.
    service = spy_service(db, adapter, bid=100.0)
    challenge = await LiveApprovalChallengeServiceV2(db).create_challenge(user_id=USER, side="BUY", symbol="BTC-USD", notional_usd=1.0)

    result = await service.place_market_buy(USER, "BTC-USD", 1.0, approval_token=challenge["approval_token"], dry_run=False)

    assert result.get("status") == "pre_submit_blocked", result
    assert adapter.calls == []
    assert result["risk_decision"]["metadata"]["live_limits"]["reduce_only_exit"] is False


@pytest.mark.asyncio
async def test_reduce_only_counts_other_open_sells(monkeypatch):
    from services.live_limits_v2 import LiveLimitsServiceV2

    monkeypatch.setenv("LIVE_MAX_OPEN_ORDERS", "5")
    db = losing_position_db(monkeypatch)
    await seed_open_sell(db, 0.006)
    await seed_open_sell(db, 0.004, state_path=("failed",))  # a final sell no longer reserves units
    limits = LiveLimitsServiceV2(db, bids({"BTC-USD": EXIT_PRICE}))

    over = await limits.check(USER, "BTC-USD", "SELL", 0.25, NOW, base_units=0.005)
    assert over.reduce_only_exit is False
    assert over.breached == ["daily_loss"]

    within = await limits.check(USER, "BTC-USD", "SELL", 0.2, NOW, base_units=0.004)
    assert within.reduce_only_exit is True
    assert within.allowed, within


@pytest.mark.asyncio
async def test_reduce_only_fails_closed_when_position_unavailable(monkeypatch):
    from services.ledger_service_v2 import LedgerServiceV2
    from services.live_limits_v2 import LiveLimitsServiceV2

    db = losing_position_db(monkeypatch)
    limits = LiveLimitsServiceV2(db, bids({"BTC-USD": EXIT_PRICE}))

    # An open sell of unknown size: the units still free to sell cannot be computed.
    await seed_open_sell(db, 0.001)
    db.live_order_transitions.docs[-1]["base_units"] = None
    monkeypatch.setenv("LIVE_MAX_OPEN_ORDERS", "5")
    unknown_size = await limits.check(USER, "BTC-USD", "SELL", 0.05, NOW, base_units=0.001)
    assert unknown_size.reduce_only_exit is False
    assert unknown_size.breached == ["daily_loss"]

    async def ledger_down(self, *args, **kwargs):
        raise ConnectionError("ledger unavailable")

    monkeypatch.setattr(LedgerServiceV2, "book_entries", ledger_down)
    assert await limits.reduce_only_exit(USER, "BTC-USD", "SELL", 0.001) is False
    down = await limits.check(USER, "BTC-USD", "SELL", 0.05, NOW, base_units=0.001)
    assert down.allowed is False
    assert down.reduce_only_exit is False


@pytest.mark.asyncio
async def test_live_order_route_lets_only_a_reduce_only_sell_past_the_daily_loss_halt(monkeypatch):
    import services.scope_enforcement_middleware_v2 as middleware_module

    db = losing_position_db(monkeypatch)
    await daily_loss_halt(db)
    monkeypatch.setattr(middleware_module, "db", db)
    middleware = middleware_module.ScopeEnforcementMiddlewareV2(app=None)
    user = {"id": USER}
    sell_path = "/api/live-trading/market-sell"

    def sell(units):
        return {"symbol": "BTC-USD", "base_units": units, "reference_price": EXIT_PRICE, "dry_run": False}

    assert await middleware.verify_live_pre_submit_safety(user, sell_path, sell(POSITION_UNITS)) is None
    assert (await middleware.verify_live_pre_submit_safety(user, sell_path, sell(0.02))).status_code == 409
    buy = {"symbol": "BTC-USD", "notional_usd": 1.0, "base_units": 0.001, "dry_run": False}
    assert (await middleware.verify_live_pre_submit_safety(user, "/api/live-trading/market-buy", buy)).status_code == 409
    assert (await middleware.verify_live_pre_submit_safety(user)).status_code == 409


# --- Batch A gate fix round 1 ---------------------------------------------------------------------------------------

# Coinbase cancelled these market buys after part of each had traded.
CANCELED_PARTIAL = {"id": "ex-cancel-1", "status": "canceled", "filled_size": "0.0001", "executed_value": "5.0", "fill_fees": "0.005", "product_id": "BTC-USD", "side": "buy"}
CANCELED_AFTER_PARTIAL = {"id": "ex-partial-1", "status": "canceled", "filled_size": "0.0005", "executed_value": "25", "fill_fees": "0.125", "product_id": "BTC-USD", "side": "buy"}
FAKE_SECRET = "FAKE-SECRET-7f3a9c"


class ResolveAfterRead:
    """Runs an action once, right after the n-th read of the live orders or the live book made while counting."""

    def __init__(self, db, n: int, action):
        self.n = n
        self.action = action
        self.reads = 0
        self.done = False
        self.counting = False
        for name in ("live_order_transitions", "ledger_entries"):
            collection = getattr(db, name)
            collection.find = self._wrap(collection.find)

    def _wrap(self, find):
        hook = self

        def wrapped(*args, **kwargs):
            cursor = find(*args, **kwargs)
            if not hook.counting:
                return cursor
            to_list = cursor.to_list

            async def to_list_then_act(limit=None):
                docs = await to_list(limit)
                hook.reads += 1
                if hook.reads == hook.n and not hook.done:
                    hook.done = True
                    hook.counting = False
                    await hook.action()
                return docs

            cursor.to_list = to_list_then_act
            return cursor

        return wrapped


@pytest.mark.asyncio
@pytest.mark.parametrize("after_read", [1, 2, 3, 4])
async def test_a_cancelled_partial_fill_resolved_during_a_limit_check_is_counted(monkeypatch, after_read):
    """I-1: the resolve lands between any two reads of one usage(); that usage still counts the 5 USD fill, or fails closed."""
    from services.live_limits_v2 import LiveLimitsError, LiveLimitsServiceV2

    exchange = FakeExchange(post_outcome=TIMEOUT, get_outcome=FakeResponse(200, CANCELED_PARTIAL))
    fake_db, service = build_service(monkeypatch, exchange)
    await place_buy(fake_db, service)
    order_id = fake_db.live_order_transitions.docs[0]["order_id"]
    limits = LiveLimitsServiceV2(fake_db, bids({"BTC-USD": 50000.0}))
    resolved = {}

    async def resolve():
        resolved.update(await service.resolve_unknown(SERVICE_USER, order_id))

    hook = ResolveAfterRead(fake_db, after_read, resolve)
    hook.counting = True
    try:
        usage = await limits.usage(SERVICE_USER, datetime.now(UTC))
    except LiveLimitsError:
        usage = None  # failing closed is safe too
    hook.counting = False

    assert hook.done, "the resolve never ran"
    assert resolved.get("status") == "canceled", resolved
    assert resolved["live_ledger"]["status"] == "recorded", resolved
    if usage is not None:
        assert usage.daily_notional_usd >= 5.0, usage
        assert usage.open_exposure_usd >= 5.0, usage


@pytest.mark.asyncio
async def test_resolve_unknown_does_not_book_while_the_limits_lock_is_held_elsewhere(monkeypatch):
    """I-1: every live booking holds the member's live_limits lock; one that cannot take it leaves the order unresolved."""
    exchange = FakeExchange(post_outcome=TIMEOUT, get_outcome=FakeResponse(200, CANCELED_PARTIAL))
    fake_db, service = build_service(monkeypatch, exchange)
    await MongoIndexServiceV2(fake_db).ensure_indexes()  # the unique lock key, as in Mongo
    await place_buy(fake_db, service)
    order_id = fake_db.live_order_transitions.docs[0]["order_id"]
    service.limits.lock_wait_seconds = 0.05
    held = {"key": f"live_limits:{SERVICE_USER}", "expires_at": "2999-01-01T00:00:00+00:00", "updated_at": "elsewhere"}
    fake_db.execution_locks.docs.append(held)

    deferred = await service.resolve_unknown(SERVICE_USER, order_id)

    assert deferred["success"] is False, deferred
    assert deferred["status"] == "submit_unknown"
    assert (await LiveOrderStateServiceV2(fake_db).latest_transition(order_id))["state"] == "submit_unknown"
    assert [entry for entry in fake_db.ledger_entries.docs if entry.get("book") == "live"] == []
    assert [halt["reason"] for halt in user_halts(fake_db, SERVICE_USER)] == [service.unknown_outcome_halt_reason(order_id)]
    assert fake_db.execution_locks.docs == [held]  # the other holder's lock is untouched

    fake_db.execution_locks.docs.clear()
    resolved = await service.resolve_unknown(SERVICE_USER, order_id)

    assert resolved["status"] == "canceled", resolved
    assert resolved["live_ledger"]["status"] == "recorded"
    assert user_halts(fake_db, SERVICE_USER) == []
    assert fake_db.execution_locks.docs == []


@pytest.mark.asyncio
async def test_limits_see_a_partial_fill_then_cancel(monkeypatch):
    """I-2: a market buy cancelled after a 25 USD partial fill counts 25, not the request and not nothing."""
    exchange = FakeExchange(post_outcome=FakeResponse(200, CANCELED_AFTER_PARTIAL))
    fake_db, service = build_service(monkeypatch, exchange)
    await MongoIndexServiceV2(fake_db).ensure_indexes()
    service.limits.bid_for = bids({"BTC-USD": 50000.0})
    fake_db.bot_configs.docs[0].update(
        {"live_max_order_notional_usd": 25.0, "live_max_daily_notional_usd": 40.0, "live_max_open_exposure_usd": 40.0}
    )
    challenge = await LiveApprovalChallengeServiceV2(fake_db).create_challenge(user_id=SERVICE_USER, side="BUY", symbol="BTC-USD", notional_usd=25.0)

    first = await service.place_market_buy(SERVICE_USER, "BTC-USD", 25.0, approval_token=challenge["approval_token"], dry_run=False)

    assert first["status"] == "canceled", first
    assert first["live_ledger"]["status"] == "recorded", first
    usage = await service.limits.usage(SERVICE_USER, datetime.now(UTC))
    assert usage.daily_notional_usd == 25.0
    assert usage.open_exposure_usd == 25.0
    assert usage.realized_pnl_usd == pytest.approx(-0.125)
    assert usage.open_orders == 0

    # 20 more fits under the member's 40 USD limits only if the cancelled order's 25 is not counted.
    follow_up = await LiveApprovalChallengeServiceV2(fake_db).create_challenge(user_id=SERVICE_USER, side="BUY", symbol="BTC-USD", notional_usd=20.0)
    second = await service.place_market_buy(SERVICE_USER, "BTC-USD", 20.0, approval_token=follow_up["approval_token"], dry_run=False)

    assert second["status"] == "blocked", second
    assert second["risk_decision"]["metadata"]["live_limits"]["breached"] == ["daily_notional", "open_exposure"]
    assert len(exchange.posts) == 1


@pytest.mark.asyncio
async def test_pending_notional_of_a_part_filled_open_order_is_its_unfilled_remainder(monkeypatch):
    """M-1: an open order with part of its fill booked still holds back what may yet trade, never less than 0."""
    from services.live_limits_v2 import LiveLimitsServiceV2

    monkeypatch.setenv("LIVE_MAX_OPEN_ORDERS", "5")
    db = FakeDB()
    states = LiveOrderStateServiceV2(db)

    async def open_buy(notional: float, booked: float) -> None:
        order = await states.create_order(
            user_id=USER, symbol="BTC-USD", side="BUY", notional_usd=notional, client_order_id=f"part-{len(db.live_order_transitions.docs)}"
        )
        for state in ("gate_checked", "risk_checked", "approved", "submitted", "acknowledged"):
            await states.transition(order_id=order["order_id"], next_state=state, reason="seeded")
        seed_position(db, booked, 50000.0, client_order_id=order["client_order_id"])

    await open_buy(10.0, 4.0)  # 6 of the 10 may still trade
    await open_buy(10.0, 12.0)  # booked more than requested: nothing is left pending

    usage = await LiveLimitsServiceV2(db, bids({"BTC-USD": 50000.0})).usage(USER, NOW)

    assert usage.open_orders == 2
    assert usage.daily_notional_usd == pytest.approx(16.0 + 6.0)
    assert usage.open_exposure_usd == pytest.approx(16.0 + 6.0)


@pytest.mark.asyncio
async def test_a_usage_failure_keeps_exception_text_out_of_the_audit_and_the_alert():
    """M-3: only the exception's class and a fixed message reach Mongo and the alert."""
    from services.live_limits_v2 import LiveLimitsServiceV2

    async def leaky_bid(symbol):
        raise ConnectionError(f"GET https://api.exchange.example/ticker?apikey={FAKE_SECRET} failed")

    db = FakeDB()
    seed_position(db, 5.0, 100.0, created_at=YESTERDAY)

    decision = await LiveLimitsServiceV2(db, leaky_bid).check(USER, "BTC-USD", "BUY", 1.0, NOW)

    assert decision.breached == ["usage_unavailable"]
    audit = next(audit for audit in db.live_order_audits.docs if audit["status"] == "live_limit_breached")
    alert = next(alert for alert in db.alerts.docs if alert["type"] == "live_limit_breached")
    assert audit["error"].startswith("ConnectionError")
    assert FAKE_SECRET not in repr(audit)
    assert FAKE_SECRET not in repr(alert)
