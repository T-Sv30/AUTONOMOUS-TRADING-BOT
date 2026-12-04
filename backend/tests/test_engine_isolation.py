"""M3 task 9 (ruling R-9B): two members' paper bots run side by side and never touch each other.

Each member's engine runs on its own recording PAPER adapter, built by BotManager.start_bot. Isolation is proven by
the calls each adapter recorded, never by replacing the engine's own code. The strategy is a test strategy injected as
the engine's planner, and the engine's cycle interval and timeout are shortened so every test runs in about a second.
"""

import asyncio
import json
import logging
import time
from datetime import UTC, datetime, timedelta

import pytest
from fakes import FakeDB
from test_bot_manager_per_member import RecordingHeartbeat

import services.bot_engine as bot_engine_module
import services.bot_manager as bot_manager_module
from services.bot_engine import BotEngine
from services.bot_manager import BotManager
from services.live_pre_submit_safety_service_v2 import LivePreSubmitSafetyServiceV2
from services.market_data_service import MarketDataService
from services.paper_execution_adapter_v2 import PaperExecutionAdapterV2

START = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
# Simulated minutes per real second: every cycle (at least CYCLE_INTERVAL apart) sees a new closed 1m candle, so each
# decision gets its own idempotency key and an always-trading strategy can trade every cycle.
SIM_SPEEDUP = 6000
CYCLE_INTERVAL = 0.02
CYCLE_TIMEOUT = 0.1
WAIT_SECONDS = 5.0
LEAK = "exchange said: key FAKE-SECRET-77e1 is invalid"
NOTIONAL = 10.0


class RecordingPaperAdapter(PaperExecutionAdapterV2):
    """A real paper adapter that records every call made on it.

    hang_on_ticker makes fetch_ticker await forever; raise_on_order makes every order raise with LEAK in its text.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.calls: list[tuple[str, str, str | None]] = []
        self.hang_on_ticker = False
        self.raise_on_order = False

    def orders(self) -> list[tuple[str, str, str | None]]:
        return [call for call in self.calls if call[0] in ("place_market_buy", "place_market_sell")]

    def cycles(self) -> int:
        # The engine reads one ticker per symbol per cycle; the members here trade one symbol.
        return sum(1 for call in self.calls if call[0] == "fetch_ticker")

    async def fetch_ticker(self, symbol):
        self.calls.append(("fetch_ticker", symbol, None))
        if self.hang_on_ticker:
            await asyncio.Event().wait()
        return await super().fetch_ticker(symbol)

    async def place_market_buy(self, symbol, notional_usd, client_order_id=None):
        self.calls.append(("place_market_buy", symbol, client_order_id))
        if self.raise_on_order:
            raise RuntimeError(LEAK)
        return await super().place_market_buy(symbol, notional_usd, client_order_id=client_order_id)

    async def place_market_sell(self, symbol, base_units, client_order_id=None):
        self.calls.append(("place_market_sell", symbol, client_order_id))
        if self.raise_on_order:
            raise RuntimeError(LEAK)
        return await super().place_market_sell(symbol, base_units, client_order_id=client_order_id)


class AlwaysTrade:
    """A test strategy: buy whenever flat, sell whenever holding, so a running bot places an order every cycle."""

    def build_plan(self, symbol, prices, has_position, base_notional=100.0):
        action = "SELL" if has_position else "BUY"
        return {"symbol": symbol, "action": action, "notional": NOTIONAL, "strategy": "always_trade", "selected": {"strategy": "always_trade"}}


def fast_engine(db, **kwargs):
    """The engine_factory: a real BotEngine with the test strategy and short cycle timings."""
    engine = BotEngine(db, **kwargs)
    engine.planner = AlwaysTrade()
    engine.cycle_interval_seconds = CYCLE_INTERVAL
    engine.cycle_retry_seconds = CYCLE_INTERVAL
    engine.cycle_timeout_seconds = CYCLE_TIMEOUT
    return engine


def scaled_clock():
    began = time.monotonic()
    return lambda: START + timedelta(seconds=(time.monotonic() - began) * SIM_SPEEDUP)


async def two_members(monkeypatch, members=("A", "B")):
    monkeypatch.setenv("TRADING_MODE", "paper")
    monkeypatch.setattr(bot_manager_module, "PaperExecutionAdapterV2", RecordingPaperAdapter)
    db = FakeDB()
    for member in members:
        await db.users.insert_one({"id": member, "roles": ["member"], "status": "active"})
        await db.bot_configs.insert_one(
            {"user_id": member, "is_active": True, "symbols": ["BTC-USD"], "max_position_notional": NOTIONAL, "cooldown_seconds": 0}
        )
    market = MarketDataService(db=db, source="simulated", clock=scaled_clock())
    manager = BotManager(db, heartbeat=RecordingHeartbeat(), market=market, engine_factory=fast_engine)
    return db, manager


def adapter_of(manager, member) -> RecordingPaperAdapter:
    adapter = manager.bot_engines[member].adapter
    assert isinstance(adapter, RecordingPaperAdapter)
    return adapter


async def wait_until(condition, within=WAIT_SECONDS) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if condition():
            return True
        await asyncio.sleep(0.01)
    return condition()


async def stop_all(manager):
    for member in list(manager.active_bots):
        await manager.stop_bot(member, reason="test_done")


def owner_by_client_order_id(db) -> dict[str, str]:
    return {trade["client_order_id"]: trade["user_id"] for trade in db.trades_v2.docs if trade.get("client_order_id")}


def alerts(db, member, alert_type):
    return [alert for alert in db.alerts.docs if alert["user_id"] == member and alert["type"] == alert_type]


def events(caplog, event, member):
    return [
        record for record in caplog.records if record.getMessage() == event and getattr(record, "extra_fields", {}).get("user_id") == member
    ]


async def test_members_orders_go_only_through_their_own_adapter(monkeypatch):
    db, manager = await two_members(monkeypatch)
    try:
        await manager.start_bot("A")
        await manager.start_bot("B")
        a, b = adapter_of(manager, "A"), adapter_of(manager, "B")
        assert a is not b

        await wait_until(lambda: len(a.orders()) >= 3 and len(b.orders()) >= 3)
    finally:
        await stop_all(manager)

    owners = owner_by_client_order_id(db)
    assert a.orders() and b.orders()
    # Every order on A's adapter is one of A's decisions, and every order on B's adapter is one of B's.
    assert {owners.get(client_order_id) for _, _, client_order_id in a.orders()} == {"A"}
    assert {owners.get(client_order_id) for _, _, client_order_id in b.orders()} == {"B"}
    a_ids = {client_order_id for _, _, client_order_id in a.orders()}
    b_ids = {client_order_id for _, _, client_order_id in b.orders()}
    assert a_ids.isdisjoint(b_ids)
    # And each member's book holds only the fills of their own adapter.
    for member, ids in (("A", a_ids), ("B", b_ids)):
        booked = {trade["client_order_id"] for trade in db.trades_v2.docs if trade["user_id"] == member and trade.get("status") == "filled"}
        assert booked and booked <= ids


async def test_halt_on_a_leaves_b_running(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    db, manager = await two_members(monkeypatch)
    await LivePreSubmitSafetyServiceV2(db).create_halt(user_id="A", scope="user", reason="member halt for test", created_by="admin-1")
    try:
        await manager.start_bot("A")
        await manager.start_bot("B")
        a, b = adapter_of(manager, "A"), adapter_of(manager, "B")

        await wait_until(lambda: a.cycles() >= 3 and len(b.orders()) >= 3)
    finally:
        await stop_all(manager)

    assert a.orders() == [], "a member-scoped halt must stop that member's paper orders"
    assert a.cycles() >= 3  # A's bot keeps cycling while halted; it only places no orders
    assert len(b.orders()) >= 3, "a halt on A must leave B trading"
    assert events(caplog, "bot_order_halted", "A")
    assert events(caplog, "bot_order_halted", "B") == []
    assert alerts(db, "A", "bot_order_halted")
    assert alerts(db, "B", "bot_order_halted") == []


async def test_kill_switch_stops_both(monkeypatch, caplog):
    """The kill switch every member's orders obey: the global halt (POST /api/ops/emergency-halt with scope global),
    read through the same LivePreSubmitSafetyServiceV2.halt_record the live pre-submit check uses.

    COINBASE_LIVE_ORDER_KILL_SWITCH is not this switch: it is the live Coinbase adapter's own last-line guard, on by
    default (and in CI), and no paper order goes through that adapter."""
    caplog.set_level(logging.INFO)
    db, manager = await two_members(monkeypatch)
    await LivePreSubmitSafetyServiceV2(db).create_halt(user_id=None, scope="global", reason="ops kill switch", created_by="admin-1")
    try:
        await manager.start_bot("A")
        await manager.start_bot("B")
        a, b = adapter_of(manager, "A"), adapter_of(manager, "B")

        await wait_until(lambda: a.cycles() >= 3 and b.cycles() >= 3)
    finally:
        await stop_all(manager)

    assert a.orders() == [] and b.orders() == [], "the global halt must stop every member's paper orders"
    assert a.cycles() >= 3 and b.cycles() >= 3
    assert events(caplog, "bot_order_halted", "A") and events(caplog, "bot_order_halted", "B")


async def test_kill_switch_released_lets_both_trade_again(monkeypatch):
    db, manager = await two_members(monkeypatch)
    safety = LivePreSubmitSafetyServiceV2(db)
    await safety.create_halt(user_id=None, scope="global", reason="ops kill switch", created_by="admin-1")
    try:
        await manager.start_bot("A")
        await manager.start_bot("B")
        a, b = adapter_of(manager, "A"), adapter_of(manager, "B")
        await wait_until(lambda: a.cycles() >= 2 and b.cycles() >= 2)
        assert a.orders() == [] and b.orders() == []

        await safety.release_halts(user_id=None, scope="global", released_by="admin-1")
        await wait_until(lambda: len(a.orders()) >= 1 and len(b.orders()) >= 1)
    finally:
        await stop_all(manager)

    assert a.orders() and b.orders()


async def test_one_engine_hanging_leaves_the_other_running(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    assert bot_engine_module.CYCLE_TIMEOUT_SECONDS == 30
    assert BotEngine(FakeDB()).cycle_timeout_seconds == 30

    db, manager = await two_members(monkeypatch)
    began = time.monotonic()
    try:
        await manager.start_bot("A")
        adapter_of(manager, "A").hang_on_ticker = True  # set before A's task first runs
        await manager.start_bot("B")
        a, b = adapter_of(manager, "A"), adapter_of(manager, "B")

        await wait_until(lambda: b.cycles() >= 3 and a.cycles() >= 2 and events(caplog, "engine_cycle_timeout", "A"))
    finally:
        await stop_all(manager)
    elapsed = time.monotonic() - began

    assert b.cycles() >= 3, "B must keep cycling while A's cycle hangs"
    assert len(b.orders()) >= 1
    timeouts = events(caplog, "engine_cycle_timeout", "A")
    assert timeouts, "A's hung cycle must be recorded as engine_cycle_timeout"
    assert timeouts[0].extra_fields["timeout_seconds"] == CYCLE_TIMEOUT
    assert alerts(db, "A", "engine_cycle_timeout")
    assert a.cycles() >= 2, "A's engine must go on to its next cycle after a timeout"
    assert a.orders() == []
    assert events(caplog, "engine_cycle_timeout", "B") == [] and alerts(db, "B", "engine_cycle_timeout") == []
    assert elapsed < WAIT_SECONDS


async def test_one_engine_raising_leaves_the_other_running(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    db, manager = await two_members(monkeypatch)
    try:
        await manager.start_bot("A")
        adapter_of(manager, "A").raise_on_order = True  # set before A's task first runs
        await manager.start_bot("B")
        a, b = adapter_of(manager, "A"), adapter_of(manager, "B")

        await wait_until(lambda: b.cycles() >= 3 and len(b.orders()) >= 2 and len(events(caplog, "bot_cycle_failed", "A")) >= 2)
    finally:
        await stop_all(manager)

    failures = alerts(db, "A", "bot_cycle_failed")
    assert failures, "A's failing cycle must be recorded"
    # Recorded by exception class name only: the exception text may echo exchange text or key material.
    assert all(alert["context"] == {"error": "RuntimeError"} for alert in failures)
    failed_logs = events(caplog, "bot_cycle_failed", "A")
    assert failed_logs and all(record.extra_fields["error"] == "RuntimeError" for record in failed_logs)
    logged = " ".join(f"{record.getMessage()} {getattr(record, 'extra_fields', {})}" for record in caplog.records)
    assert "FAKE-SECRET" not in logged and "exchange said" not in logged
    assert "FAKE-SECRET" not in json.dumps(db.alerts.docs, default=str)

    assert len(failed_logs) >= 2 and len(a.orders()) >= 2, "A's engine must go on cycling after a cycle raises"
    assert b.cycles() >= 3 and len(b.orders()) >= 2, "B must keep trading while A's cycles raise"
    assert alerts(db, "B", "bot_cycle_failed") == []


@pytest.mark.parametrize("member", ["A", "B"])
async def test_a_user_halt_reads_through_the_live_pre_submit_halt_lookup(monkeypatch, member):
    """The engine's halt check and the live pre-submit check agree for each member (one source: halt_record)."""
    db, manager = await two_members(monkeypatch)
    safety = LivePreSubmitSafetyServiceV2(db)
    await safety.create_halt(user_id=member, scope="user", reason="member halt for test", created_by="admin-1")
    engine = fast_engine(db, market=manager.market, adapter=RecordingPaperAdapter(market_data=manager.market), owns_market=False)
    other = "B" if member == "A" else "A"

    assert (await safety.halt_record(member)) is not None and (await safety.halt_record(other)) is None
    assert await engine.order_halt(member) is not None
    assert await engine.order_halt(other) is None
