"""M3 task 9 (ruling R-9A): a runaway strategy that signals buy every cycle cannot trade past the limits.

Live side: the harness takes the strategy's buy signal each cycle and sends it down the manual live market-buy path,
LiveTradingServiceV2 with a recording adapter, behind the live gate, the approval challenge, LiveLimitsServiceV2 and
LivePreSubmitSafetyServiceV2, wired as production wires them. No bot reaches this path: in M3 every bot is paper.

Paper side: the same strategy driven through BotEngine on a recording paper adapter is capped by the paper risk guard.
"""

import logging
from datetime import UTC, datetime, timedelta

from fakes import FakeDB
from test_engine_isolation import RecordingPaperAdapter

from services.bot_engine import BotEngine
from services.live_approval_challenge_service_v2 import LiveApprovalChallengeServiceV2
from services.live_order_state_service_v2 import LiveOrderStateServiceV2
from services.live_trading_gate_v2 import LiveTradingGateConfig, LiveTradingGateV2
from services.live_trading_service_v2 import LiveTradingServiceV2
from services.market_data_service import MarketDataService

USER = "runaway-user"
SYMBOL = "BTC-USD"
CYCLES = 20
ORDER_USD = 10.0
DAILY_NOTIONAL_USD = 50.0
PRICE = 50000.0


class AlwaysBuy:
    """The runaway strategy: buy, every cycle, whatever it holds."""

    def signal(self) -> str:
        return "BUY"

    def build_plan(self, symbol, prices, has_position, base_notional=100.0):
        return {"symbol": symbol, "action": self.signal(), "notional": ORDER_USD, "strategy": "always_buy", "selected": {"strategy": "always_buy"}}


class RecordingLiveAdapter:
    """Stands in for the exchange behind LiveTradingServiceV2: records every call and fills each buy in full."""

    adapter_name = "recording_exchange"

    def __init__(self):
        self.calls: list[tuple[str, str, float, str | None]] = []

    async def place_market_buy(self, symbol, notional_usd, client_order_id=None, dry_run=False):
        self.calls.append(("place_market_buy", symbol, float(notional_usd), client_order_id))
        number = len(self.calls)
        return {
            "success": True,
            "order_id": f"rec-order-{number}",
            "client_order_id": client_order_id,
            "trade_id": f"rec-trade-{number}",
            "status": "filled",
            "symbol": symbol,
            "side": "BUY",
            "filled_price": PRICE,
            "base_units": round(float(notional_usd) / PRICE, 12),
            "notional_usd": float(notional_usd),
            "fee_usd": 0.0,
            "fee_currency": "USD",
            "filled_at": datetime.now(UTC).isoformat(),
            "live_execution": True,
            "execution_adapter": self.adapter_name,
        }

    async def place_market_sell(self, symbol, base_units, client_order_id=None, dry_run=False):
        self.calls.append(("place_market_sell", symbol, float(base_units), client_order_id))
        raise AssertionError("the runaway strategy never sells")


async def bid(symbol: str) -> float:
    return PRICE


def live_service(monkeypatch):
    """Satisfy the live prerequisites the way the existing live service tests do; nothing in production is bypassed."""
    monkeypatch.setenv("TRADING_MODE", "live-trading")
    monkeypatch.setenv("LIVE_MAX_DAILY_NOTIONAL_USD", str(DAILY_NOTIONAL_USD))
    # Only the daily notional cap is under test: the other caps sit above anything this run can reach.
    monkeypatch.setenv("LIVE_MAX_OPEN_EXPOSURE_USD", "1000")
    monkeypatch.setenv("LIVE_MAX_ORDERS_PER_DAY", "100")
    for name in ("LIVE_MAX_DAILY_LOSS_USD", "LIVE_MAX_OPEN_ORDERS", "LIVE_REQUIRE_FRESH_RECONCILIATION"):
        monkeypatch.delenv(name, raising=False)
    db = FakeDB()
    db.bot_configs.docs.append({"user_id": USER, "live_trading_enabled": True})
    db.live_readonly_reports.docs.append({"user_id": USER, "checked_at": datetime.now(UTC).isoformat(), "status": "ok"})
    adapter = RecordingLiveAdapter()
    gate = LiveTradingGateV2(LiveTradingGateConfig(live_trading_enabled=True, execution_adapter="coinbase_exchange_v2", signed_approval_required=True))
    return db, adapter, LiveTradingServiceV2(db, adapter=adapter, gate=gate, bid_for=bid)


async def test_strategy_that_buys_every_cycle_halts_at_the_limit(monkeypatch):
    db, adapter, service = live_service(monkeypatch)
    strategy = AlwaysBuy()
    challenges = LiveApprovalChallengeServiceV2(db)
    states = LiveOrderStateServiceV2(db)
    results = []

    for _ in range(CYCLES):
        assert strategy.signal() == "BUY"
        challenge = await challenges.create_challenge(user_id=USER, side="BUY", symbol=SYMBOL, notional_usd=ORDER_USD)
        result = await service.place_market_buy(USER, SYMBOL, ORDER_USD, approval_token=challenge["approval_token"], dry_run=False)
        results.append(result)
        if result.get("status") == "filled":
            # The post-submit reconciliation an operator completes before the next order. Without it the next order
            # is refused anyway (an unresolved order blocks it), so this is the most permissive case.
            await states.transition(order_id=result["live_order_id"], next_state="reconciled", reason="reconciled against the exchange")

    assert len(adapter.calls) == 5, adapter.calls
    assert all(call[0] == "place_market_buy" and call[2] == ORDER_USD for call in adapter.calls)
    assert [result["status"] for result in results] == ["filled"] * 5 + ["blocked"] * (CYCLES - 5), [r.get("status") for r in results]

    for refused in results[5:]:
        assert refused["success"] is False
        assert refused["risk_decision"]["metadata"]["live_limits"]["breached"] == ["daily_notional"]
        limit_check = next(check for check in refused["risk_decision"]["checks"] if check["name"] == "live_limits")
        assert limit_check["passed"] is False

    # Every refusal is recorded: an audit row and an alert per refused order.
    breaches = [audit for audit in db.live_order_audits.docs if audit.get("status") == "live_limit_breached"]
    assert len(breaches) == CYCLES - 5
    assert all(audit["breached"] == ["daily_notional"] for audit in breaches)
    assert any(alert["type"] == "live_limit_breached" and alert["user_id"] == USER for alert in db.alerts.docs)
    # A daily-notional breach refuses orders; it creates no halt (only a daily-loss breach does).
    assert [halt for halt in db.live_halts.docs if halt.get("active")] == []

    booked = [entry for entry in db.ledger_entries.docs if entry.get("book") == "live" and entry.get("event_type") == "BUY_FILL"]
    assert sum(float(entry["amount_usd"]) for entry in booked) == DAILY_NOTIONAL_USD


async def test_the_same_strategy_on_a_paper_bot_is_capped_by_the_paper_risk_guard(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("TRADING_MODE", "paper")
    db = FakeDB()
    db.bot_configs.docs.append(
        {
            "user_id": USER,
            "is_active": True,
            "symbols": ["BTC-USD", "ETH-USD"],
            "max_open_positions": 1,
            "max_position_notional": ORDER_USD,
            "cooldown_seconds": 0,
        }
    )
    clock = {"now": datetime(2026, 12, 4, 12, 0, tzinfo=UTC)}
    market = MarketDataService(db=db, source="simulated", clock=lambda: clock["now"])
    adapter = RecordingPaperAdapter(market_data=market)
    engine = BotEngine(db, market=market, adapter=adapter, owns_market=False)
    engine.planner = AlwaysBuy()

    for _ in range(CYCLES):
        await engine.cycle(USER)
        clock["now"] += timedelta(minutes=2)  # a new closed candle, so every cycle is a new decision

    orders = adapter.orders()
    assert [(method, symbol) for method, symbol, _ in orders] == [("place_market_buy", "BTC-USD")]
    refusals = [
        record.extra_fields
        for record in caplog.records
        if record.getMessage() == "buy_blocked" and record.extra_fields.get("user_id") == USER
    ]
    assert len(refusals) == CYCLES
    assert all(refusal["symbol"] == "ETH-USD" and refusal["reason"] == "max open positions reached" for refusal in refusals)
