import asyncio
import logging
from datetime import UTC, datetime

from pymongo.errors import DuplicateKeyError

from services.alert_service import AlertService
from services.exchange_adapter_v2 import ExchangeAdapter
from services.execution_control_v2 import ExecutionControlV2
from services.execution_service_v2 import ExecutionServiceV2
from services.live_pre_submit_safety_service_v2 import LivePreSubmitSafetyServiceV2
from services.market_data_service import MarketDataService, MarketDataUnavailable
from services.paper_execution_adapter_v2 import PaperExecutionAdapterV2
from services.portfolio_service_v2 import PortfolioServiceV2
from services.risk_guard_v2 import RiskGuardV2
from services.signal_planner_v2 import SignalPlannerV2
from services.structured_logging import log_event
from services.trading_mode_v2 import TradingModeError, TradingModeService
from services.trading_service_v2 import TradingServiceV2

logger = logging.getLogger(__name__)

# One cycle may take this long; a cycle that runs over is cancelled, recorded as engine_cycle_timeout, and the engine
# goes on with its next cycle. Each member's engine is its own task, so a hung cycle never holds up another member.
CYCLE_TIMEOUT_SECONDS = 30
CYCLE_INTERVAL_SECONDS = 8
CYCLE_RETRY_SECONDS = 3
CYCLE_TIMEOUT_EVENT = "engine_cycle_timeout"
CYCLE_FAILED_EVENT = "bot_cycle_failed"
ORDER_HALTED_EVENT = "bot_order_halted"
ALERT_DEDUPE_SECONDS = 300


class BotEngine:
    def __init__(
        self,
        db,
        market: MarketDataService | None = None,
        adapter: ExchangeAdapter | None = None,
        owns_market: bool = True,
    ):
        """One member's paper bot.

        adapter is the member's own ExchangeAdapter; current prices and orders go through it. In M3 every bot is
        paper, so only a PaperExecutionAdapterV2 is accepted: a key-backed adapter is refused here (TypeError).
        owns_market False leaves a shared market data service open when the engine stops.
        """
        if adapter is not None and not isinstance(adapter, PaperExecutionAdapterV2):
            raise TypeError("A bot engine runs on the paper adapter only")
        self.db = db
        self.alerts = AlertService(db)
        self.market = market or (adapter.market_data if adapter is not None else MarketDataService(db=db))
        self._owns_market = owns_market
        # Decisions and paper fills read prices through the same market service.
        self.adapter = adapter or PaperExecutionAdapterV2(market_data=self.market)
        self.execution = ExecutionServiceV2(TradingServiceV2(self.adapter))
        self.execution_control = ExecutionControlV2(db)
        self.portfolio = PortfolioServiceV2(db)
        self.planner = SignalPlannerV2()
        self.mode = TradingModeService()
        # Halts and the kill switch (the global halt) are read through the live pre-submit check's own lookup.
        self.pre_submit = LivePreSubmitSafetyServiceV2(db)
        self.cycle_timeout_seconds: float = CYCLE_TIMEOUT_SECONDS
        self.cycle_interval_seconds: float = CYCLE_INTERVAL_SECONDS
        self.cycle_retry_seconds: float = CYCLE_RETRY_SECONDS
        self.running = False

    async def start(self, user_id: str):
        self.running = True
        log_event(logger, logging.INFO, "bot_started", user_id=user_id)

        while self.running:
            completed = await self.run_cycle(user_id)
            await asyncio.sleep(self.cycle_interval_seconds if completed else self.cycle_retry_seconds)

    async def run_cycle(self, user_id: str) -> bool:
        """One cycle under the cycle timeout. True when it completed or timed out, False when it raised.

        A timeout or an exception is recorded (by event name and exception class only) and never ends the loop.
        """
        budget = asyncio.timeout(self.cycle_timeout_seconds)
        try:
            async with budget:
                await self.cycle(user_id)
            return True
        except TimeoutError as exc:
            if not budget.expired():
                await self.report_cycle_failure(user_id, exc)
                return False
            await self.report_cycle_timeout(user_id)
            return True
        except Exception as exc:
            await self.report_cycle_failure(user_id, exc)
            return False

    async def report_cycle_timeout(self, user_id: str) -> None:
        log_event(logger, logging.ERROR, CYCLE_TIMEOUT_EVENT, user_id=user_id, timeout_seconds=self.cycle_timeout_seconds)
        await self._alert_quietly(
            user_id,
            CYCLE_TIMEOUT_EVENT,
            "error",
            "Bot cycle timed out; the next cycle runs as usual",
            {"timeout_seconds": self.cycle_timeout_seconds},
            dedupe_seconds=ALERT_DEDUPE_SECONDS,
        )

    async def report_cycle_failure(self, user_id: str, exc: Exception) -> None:
        # Class name only: the exception text may echo exchange responses or key material.
        error = exc.__class__.__name__
        log_event(logger, logging.ERROR, CYCLE_FAILED_EVENT, user_id=user_id, error=error)
        await self._alert_quietly(user_id, CYCLE_FAILED_EVENT, "error", "Bot cycle failed", {"error": error})

    async def _alert_quietly(self, user_id: str, alert_type: str, severity: str, message: str, context: dict, dedupe_seconds: int = 0) -> None:
        """Alert, but a failing alert path never ends the bot's loop."""
        try:
            await self.alerts.emit(user_id, alert_type, severity, message, context, dedupe_seconds=dedupe_seconds)
        except Exception as exc:
            log_event(logger, logging.ERROR, "bot_alert_failed", user_id=user_id, alert_type=alert_type, error=exc.__class__.__name__)

    async def stop(self):
        self.running = False
        if self._owns_market:
            await self.market.close()

    def _now(self) -> datetime:
        clock = getattr(self.market, "clock", None)
        return clock() if clock else datetime.now(UTC)

    async def cycle(self, user_id: str):
        config = await self.db.bot_configs.find_one({"user_id": user_id})
        if not config or not config.get("is_active"):
            return

        risk = RiskGuardV2.from_config(config)
        await self.portfolio.ensure_account_state(user_id, now=self._now())
        symbols = config.get("symbols", ["BTC-USD"])
        price_map = await self.get_price_map(user_id, symbols)
        snapshot = await self.portfolio.update_risk_snapshot(user_id, price_map, now=self._now(), max_drawdown_pct=risk.max_drawdown_pct)
        state = await self.db.portfolio_state.find_one({"user_id": user_id}) or {}
        positions = await self.portfolio.get_positions(user_id)
        metrics = risk.portfolio_metrics(state, positions, price_map)
        metrics["daily_loss_pct"] = max(metrics.get("daily_loss_pct", 0.0), max(0.0, -float(snapshot.get("daily_pnl", 0.0)) / (float(snapshot.get("max_equity", 1.0)) or 1.0)))
        metrics["drawdown_pct"] = max(metrics.get("drawdown_pct", 0.0), float(snapshot.get("current_drawdown", 0.0)))
        kill = risk.should_kill_switch(metrics)

        if metrics.get("drawdown_pct", 0.0) >= (risk.max_drawdown_pct * 0.8):
            await self.alerts.emit(user_id, "abnormal_drawdown", "warning", "Drawdown is approaching halt threshold", metrics)

        if kill.get("triggered"):
            await self.halt_bot(user_id, kill.get("reason"), metrics)
            return

        if self.mode.is_readonly:
            log_event(logger, logging.INFO, "execution_disabled_readonly", user_id=user_id)
            return

        for symbol in symbols:
            positions = await self.portfolio.get_positions(user_id)
            state = await self.db.portfolio_state.find_one({"user_id": user_id}) or {}
            try:
                await self.process_symbol(user_id, symbol, positions, state, risk, price_map)
            except MarketDataUnavailable as exc:
                await self.report_market_data_failure(user_id, symbol, exc)

    async def order_halt(self, user_id: str) -> dict | None:
        """The active halt that blocks this member's orders, or None.

        The same lookup the live pre-submit check uses: a halt on this member or the global halt (the kill switch that
        stops every member). If the lookup fails, orders are blocked (fail closed).
        """
        try:
            return await self.pre_submit.halt_record(user_id)
        except Exception as exc:
            log_event(logger, logging.ERROR, "halt_lookup_failed", user_id=user_id, error=exc.__class__.__name__)
            return {"scope": "unknown", "reason": "halt_lookup_failed"}

    async def blocked_by_halt(self, user_id: str, symbol: str, side: str) -> bool:
        halt = await self.order_halt(user_id)
        if halt is None:
            return False
        scope = halt.get("scope")
        log_event(logger, logging.WARNING, ORDER_HALTED_EVENT, user_id=user_id, symbol=symbol, side=side, scope=scope)
        await self._alert_quietly(
            user_id,
            ORDER_HALTED_EVENT,
            "warning",
            f"Paper {side.lower()} for {symbol} not placed: orders are halted",
            {"symbol": symbol, "side": side, "scope": scope},
            dedupe_seconds=ALERT_DEDUPE_SECONDS,
        )
        return True

    async def halt_bot(self, user_id: str, reason: str, metrics=None):
        await self.db.bot_configs.update_one(
            {"user_id": user_id},
            {"$set": {"is_active": False, "halt_reason": reason, "updated_at": self._now().isoformat()}},
        )
        log_event(logger, logging.WARNING, "bot_halted", user_id=user_id, reason=reason)
        await self.alerts.emit(user_id, "bot_halted", "critical", f"Bot halted: {reason}", metrics or {})

    async def get_price_map(self, user_id, symbols):
        price_map = {}
        for symbol in symbols:
            try:
                ticker = await self.adapter.fetch_ticker(symbol)
                price_map[symbol] = float(ticker.last)
            except Exception as exc:
                await self.report_market_data_failure(user_id, symbol, exc)
        return price_map

    async def report_market_data_failure(self, user_id, symbol, exc):
        log_event(logger, logging.WARNING, "market_data_failed", user_id=user_id, symbol=symbol, error=str(exc))
        await self.alerts.emit(
            user_id,
            "market_data_failed",
            "warning",
            f"Market data unavailable for {symbol}",
            {"symbol": symbol, "error": str(exc)},
            dedupe_seconds=300,
        )

    async def process_symbol(self, user_id, symbol, positions, state, risk: RiskGuardV2, price_map):
        timeframe = "1m"
        hist = await self.market.get_historical_data(symbol, periods=120, timeframe=timeframe)
        prices = [h["price"] for h in hist if h.get("price")]
        position = next((p for p in positions if p["symbol"] == symbol), None)
        plan = self.planner.build_plan(symbol, prices, has_position=bool(position))
        # The idempotency key is per decision: the last closed candle the plan was built from.
        plan["timeframe"] = timeframe
        plan["decision_candle_close"] = hist[-1]["timestamp"] if hist else None

        if plan["action"] == "BUY" and not position:
            metrics = risk.portfolio_metrics(state, positions, {**price_map, symbol: prices[-1] if prices else 0.0})
            guard = risk.can_open_position(metrics, positions, plan.get("notional", 0.0), state.get("last_trade_at"), now=self._now())
            if guard["allowed"]:
                plan["notional"] = guard["notional"]
                await self.execute_buy(user_id, symbol, guard["notional"], plan)
            else:
                log_event(logger, logging.INFO, "buy_blocked", user_id=user_id, symbol=symbol, reason=guard.get("reason"))

        elif plan["action"] == "SELL" and position:
            await self.execute_sell(user_id, symbol, position, plan)

    async def claim_order(self, user_id, symbol, side, idempotency_key, context) -> bool:
        """Claim the decision before the adapter is called; a rival claim means this order is never sent."""
        client_order_id = ExecutionServiceV2.build_client_order_id(side, symbol, idempotency_key)
        if await self.portfolio.claim_trade(user_id, symbol, side, idempotency_key, client_order_id, context):
            return True
        log_event(logger, logging.WARNING, "duplicate_order_skipped", user_id=user_id, symbol=symbol, side=side, idempotency_key=idempotency_key)
        await self.alerts.emit(
            user_id,
            "duplicate_order_blocked",
            "warning",
            f"Duplicate {side.lower()} order for {symbol} blocked before it was sent",
            {"symbol": symbol, "side": side, "idempotency_key": idempotency_key},
        )
        return False

    async def execute_buy(self, user_id, symbol, notional, context):
        if await self.blocked_by_halt(user_id, symbol, "BUY"):
            return

        try:
            self.mode.assert_can_trade()
        except TradingModeError as exc:
            log_event(logger, logging.WARNING, "execution_mode_blocked", user_id=user_id, symbol=symbol, side="BUY", error=str(exc))
            await self.alerts.emit(user_id, "execution_mode_blocked", "warning", str(exc), {"symbol": symbol, "side": "BUY"})
            return

        idempotency_key = self.execution_control.build_idempotency_key(user_id, symbol, "BUY", context)
        if await self.execution_control.already_executed(idempotency_key):
            log_event(logger, logging.INFO, "duplicate_order_skipped", user_id=user_id, symbol=symbol, side="BUY")
            return

        lock = await self.execution_control.acquire_lock(user_id, symbol, "BUY")
        if not lock.get("acquired"):
            log_event(logger, logging.INFO, "execution_lock_blocked", user_id=user_id, symbol=symbol, side="BUY", reason=lock.get("reason"))
            return

        try:
            if not await self.claim_order(user_id, symbol, "BUY", idempotency_key, context):
                return
            order = await self.execution.buy(symbol, notional, signal_snapshot=context, idempotency_key=idempotency_key)
            order["idempotency_key"] = idempotency_key
            try:
                await self.portfolio.record_trade_attempt(user_id, symbol, "BUY", order, context)
            except DuplicateKeyError:
                # Only reachable if the pending claim vanished and another attempt claimed the key meanwhile.
                log_event(logger, logging.WARNING, "duplicate_order_skipped", user_id=user_id, symbol=symbol, side="BUY", idempotency_key=idempotency_key)
                return
            if not order.get("success"):
                log_event(logger, logging.ERROR, "execution_failed", user_id=user_id, symbol=symbol, side="BUY", order=order)
                await self.alerts.emit(user_id, "execution_failed", "error", f"Buy failed for {symbol}", order)
                return

            await self.portfolio.record_buy_fill(user_id, symbol, order["filled_price"], order["base_units"], order["notional_usd"], order.get("fee_usd", 0.0), order=order)
            await self.db.portfolio_state.update_one({"user_id": user_id}, {"$set": {"last_trade_at": self._now().isoformat()}}, upsert=True)
            await self.portfolio.update_risk_snapshot(user_id, {symbol: float(order["filled_price"])}, now=self._now())
        finally:
            await self.execution_control.release_lock(lock["key"])

    async def execute_sell(self, user_id, symbol, position, context):
        if await self.blocked_by_halt(user_id, symbol, "SELL"):
            return

        try:
            self.mode.assert_can_trade()
        except TradingModeError as exc:
            log_event(logger, logging.WARNING, "execution_mode_blocked", user_id=user_id, symbol=symbol, side="SELL", error=str(exc))
            await self.alerts.emit(user_id, "execution_mode_blocked", "warning", str(exc), {"symbol": symbol, "side": "SELL"})
            return

        idempotency_key = self.execution_control.build_idempotency_key(user_id, symbol, "SELL", context)
        if await self.execution_control.already_executed(idempotency_key):
            log_event(logger, logging.INFO, "duplicate_order_skipped", user_id=user_id, symbol=symbol, side="SELL")
            return

        lock = await self.execution_control.acquire_lock(user_id, symbol, "SELL")
        if not lock.get("acquired"):
            log_event(logger, logging.INFO, "execution_lock_blocked", user_id=user_id, symbol=symbol, side="SELL", reason=lock.get("reason"))
            return

        try:
            if not await self.claim_order(user_id, symbol, "SELL", idempotency_key, context):
                return
            order = await self.execution.sell(symbol, position["base_units"], idempotency_key=idempotency_key)
            order["idempotency_key"] = idempotency_key
            try:
                await self.portfolio.record_trade_attempt(user_id, symbol, "SELL", order, context)
            except DuplicateKeyError:
                # Only reachable if the pending claim vanished and another attempt claimed the key meanwhile.
                log_event(logger, logging.WARNING, "duplicate_order_skipped", user_id=user_id, symbol=symbol, side="SELL", idempotency_key=idempotency_key)
                return
            if not order.get("success"):
                log_event(logger, logging.ERROR, "execution_failed", user_id=user_id, symbol=symbol, side="SELL", order=order)
                await self.alerts.emit(user_id, "execution_failed", "error", f"Sell failed for {symbol}", order)
                return

            result = await self.portfolio.record_sell_fill(user_id, symbol, order["filled_price"], order["base_units"], order.get("fee_usd", 0.0), order=order)
            await self.db.trades_v2.update_one({"idempotency_key": idempotency_key, "idempotency_claim": True}, {"$set": {"realized_pnl": result.get("realized_pnl", 0.0)}})
            await self.db.portfolio_state.update_one({"user_id": user_id}, {"$set": {"last_trade_at": self._now().isoformat()}}, upsert=True)
            await self.portfolio.update_risk_snapshot(user_id, {symbol: float(order["filled_price"])}, now=self._now())
        finally:
            await self.execution_control.release_lock(lock["key"])
