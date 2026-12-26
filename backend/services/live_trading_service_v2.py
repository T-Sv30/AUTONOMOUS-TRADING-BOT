import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import Any

from services.alert_service import AlertService
from services.coinbase_live_execution_adapter_v2 import (
    CoinbaseLiveExecutionAdapterV2,
    CoinbaseLiveExecutionError,
    CoinbaseLiveOrderUnknownOutcome,
)
from services.exchange_adapter_v2 import AdapterFillsIncomplete, OrderResult
from services.execution_service_v2 import ExecutionServiceV2
from services.live_approval_challenge_service_v2 import (
    LiveApprovalChallengeError,
    LiveApprovalChallengeServiceV2,
)
from services.live_fill_recorder_v2 import ExchangeFill, LiveFillRecorderV2, LiveLedgerError, symbol_currencies
from services.live_limits_v2 import LiveLimitsServiceV2
from services.live_manual_order_lifecycle_service_v2 import (
    LiveManualOrderLifecycleServiceV2,
)
from services.live_order_audit_service_v2 import LiveOrderAuditServiceV2
from services.live_order_state_service_v2 import LiveOrderState
from services.live_submit_policy_v2 import LiveSubmitPolicyV2
from services.live_trading_gate_v2 import LiveTradingGateV2
from services.trading_mode_v2 import TradingModeService

logger = logging.getLogger(__name__)

# Statuses after which an order's cumulative fill no longer changes.
FINAL_FILL_STATUSES = ("filled", "canceled")
LIVE_LEDGER_ERROR_MESSAGE = "live fill could not be booked"
# Exchange errors are stored as "<exception class>: <fixed message>" (the M-3 rule): their raw text may carry
# request URLs, response bodies or credentials, so it goes nowhere: not to Mongo, audits, alerts, responses or
# logs. Adapter failures are logged by exception class only, without a traceback.
SUBMIT_UNKNOWN_MESSAGE = "live order outcome unknown after send"
SUBMIT_REJECTED_MESSAGE = "live order rejected by the exchange"
SUBMIT_ADAPTER_ERROR_MESSAGE = "live order adapter error"
RESOLVE_LOOKUP_FAILED_MESSAGE = "order lookup by client order id failed"
RESOLVE_FILLS_INCOMPLETE_MESSAGE = "the order's fills do not match its filled size"
# An order the exchange does not know is marked failed only this long after it went unknown: a fresh order may not be
# listed yet, and failing it early would release the halt while it could still fill.
UNKNOWN_NOT_FOUND_GRACE = timedelta(minutes=15)
# Statuses after which an order's lookup result is final and can be settled.
FINAL_LOOKUP_STATUSES = ("filled", "canceled", "rejected")
FILL_TOTAL_TOLERANCE = 1e-9
# Orders placed before the exchange was recorded on them were placed by the operator adapter, the only live
# placement path until then.
LEGACY_ORDER_EXCHANGE = CoinbaseLiveExecutionAdapterV2.adapter_name
ALERT_DEDUPE_SECONDS = 3600
# The order lookup runs while the member's live_limits lock is held (60 s TTL): it gets this long, well inside the TTL,
# so the lock can never lapse under a resolve. A lookup past it leaves the order submit_unknown.
RESOLVE_LOOKUP_BUDGET_SECONDS = 45
RESOLVE_LOOKUP_TIMEOUT_MESSAGE = "order lookup by client order id ran past its time budget"
# An order whose lookup keeps failing (unavailable or inconclusive) this long after it went unknown alerts the member
# and every admin, deduplicated hourly.
UNKNOWN_LOOKUP_INCONCLUSIVE_ALERT = "live_order_unknown_lookup_inconclusive"


class LiveTradingServiceV2:
    """Gated manual live execution orchestration.

    This service is the manual live order entrypoint. It keeps the existing live
    gate and adapter boundaries, while wiring in:

    - signed approval challenges, verified and consumed here for every
      non-dry-run order before the gate runs;
    - live order lifecycle state transitions;
    - persisted live risk decisions, including the cumulative live limits, checked under the member's
      live_limits lock, which is held until the order is submitted and its fill booked, or until it fails;
    - pre-submit safety checks;
    - post-submit reconciliation requirements;
    - hash-chained live audit records.

    It does not enable autonomous live trading.
    """

    def __init__(
        self,
        db,
        adapter: CoinbaseLiveExecutionAdapterV2 | None = None,
        gate: LiveTradingGateV2 | None = None,
        bid_for: Callable[[str], Awaitable[float]] | None = None,
    ):
        self.db = db
        self.adapter = adapter or CoinbaseLiveExecutionAdapterV2()
        self.gate = gate or LiveTradingGateV2()
        self.audits = LiveOrderAuditServiceV2(db)
        self.lifecycle = LiveManualOrderLifecycleServiceV2(db)
        self.limits = LiveLimitsServiceV2(db, bid_for or self.exchange_bid)

    async def exchange_bid(self, symbol: str) -> float:
        """The exchange's current bid, which marks open live positions for the daily loss limit."""
        ticker = await self.adapter.get_product_ticker(symbol)
        return float(ticker.get("bid") or 0.0)

    @staticmethod
    def utc_now() -> str:
        return datetime.now(UTC).isoformat()

    async def _user_config(self, user_id: str) -> dict[str, Any]:
        return await self.db.bot_configs.find_one({"user_id": user_id}, {"_id": 0}) or {}

    async def _audit(self, record: dict[str, Any]) -> dict[str, Any]:
        return await self.audits.append(record)

    async def _verify_approval(
        self,
        *,
        user_id: str,
        symbol: str,
        side: str,
        notional_usd: float,
        base_units: float | None,
        reference_price: float | None,
        approval_token: str | None,
    ) -> dict[str, Any]:
        challenges = LiveApprovalChallengeServiceV2(self.db)
        if side == "BUY":
            return await challenges.verify_and_consume(
                user_id=user_id,
                approval_token=approval_token,
                side="BUY",
                symbol=symbol,
                notional_usd=notional_usd,
            )
        return await challenges.verify_and_consume(
            user_id=user_id,
            approval_token=approval_token,
            side="SELL",
            symbol=symbol,
            base_units=base_units,
            reference_price=reference_price,
        )

    async def preview_market_buy(
        self,
        user_id: str,
        symbol: str,
        notional_usd: float,
    ) -> dict[str, Any]:
        return await self.place_market_buy(
            user_id=user_id,
            symbol=symbol,
            notional_usd=notional_usd,
            dry_run=True,
        )

    async def place_market_buy(
        self,
        user_id: str,
        symbol: str,
        notional_usd: float,
        approval_token: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return await self._place_manual_order(
            user_id=user_id,
            symbol=symbol,
            side="BUY",
            notional_usd=float(notional_usd),
            base_units=None,
            reference_price=None,
            approval_token=approval_token,
            dry_run=dry_run,
        )

    async def preview_market_sell(
        self,
        user_id: str,
        symbol: str,
        base_units: float,
        reference_price: float,
    ) -> dict[str, Any]:
        return await self.place_market_sell(
            user_id=user_id,
            symbol=symbol,
            base_units=base_units,
            reference_price=reference_price,
            dry_run=True,
        )

    async def place_market_sell(
        self,
        user_id: str,
        symbol: str,
        base_units: float,
        reference_price: float,
        approval_token: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        notional_usd = float(base_units) * float(reference_price)
        return await self._place_manual_order(
            user_id=user_id,
            symbol=symbol,
            side="SELL",
            notional_usd=notional_usd,
            base_units=float(base_units),
            reference_price=float(reference_price),
            approval_token=approval_token,
            dry_run=dry_run,
        )

    async def _place_manual_order(
        self,
        *,
        user_id: str,
        symbol: str,
        side: str,
        notional_usd: float,
        base_units: float | None,
        reference_price: float | None,
        approval_token: str | None,
        dry_run: bool,
    ) -> dict[str, Any]:
        user_config = await self._user_config(user_id)
        mode = TradingModeService().mode.value

        client_order_id = ExecutionServiceV2.build_client_order_id(
            f"manual_{side.lower()}",
            symbol,
            f"{user_id}:{symbol}:{side}:{self.utc_now()}",
        )

        lifecycle_order = await self.lifecycle.begin(
            user_id=user_id,
            symbol=symbol,
            side=side,
            notional_usd=notional_usd,
            base_units=base_units,
            client_order_id=client_order_id,
            dry_run=dry_run,
            exchange=getattr(self.adapter, "adapter_name", None),
        )
        live_order_id = lifecycle_order["order_id"]
        order_fields = {
            "user_id": user_id,
            "symbol": symbol,
            "side": side,
            "notional_usd": round(float(notional_usd), 8),
            "base_units": round(float(base_units), 12) if base_units is not None else None,
            "reference_price": reference_price,
            "client_order_id": client_order_id,
            "live_order_id": live_order_id,
            "dry_run": dry_run,
        }

        if not dry_run:
            try:
                await self._verify_approval(
                    user_id=user_id,
                    symbol=symbol,
                    side=side,
                    notional_usd=notional_usd,
                    base_units=base_units,
                    reference_price=reference_price,
                    approval_token=approval_token,
                )
            except LiveApprovalChallengeError as exc:
                await self.lifecycle.blocked(
                    live_order_id,
                    "manual live order approval challenge rejected",
                    {"approval_error": str(exc)},
                )
                audit = await self._audit({**order_fields, "status": "approval_rejected", "reason": str(exc)})
                return {
                    "success": False,
                    "status": "approval_rejected",
                    "live_order_id": live_order_id,
                    "reason": str(exc),
                    "audit": audit,
                }

        gate = self.gate.safe_preflight(
            trading_mode=mode,
            user_config=user_config,
            symbol=symbol,
            side=side,
            notional_usd=notional_usd,
            approval_token=approval_token,
            dry_run=dry_run,
        )
        await self.lifecycle.gate_checked(live_order_id, gate)

        # Two orders of one member are limit-checked one after the other: the lock is held from the limit check
        # until the order is submitted and booked, or fails, so the second sees the first's fill or pending notional.
        limits_lock = await self.limits.acquire_lock(user_id) if not dry_run else None
        try:
            return await self._risk_check_and_submit(
                user_id=user_id,
                symbol=symbol,
                side=side,
                notional_usd=notional_usd,
                base_units=base_units,
                reference_price=reference_price,
                approval_token=approval_token,
                dry_run=dry_run,
                user_config=user_config,
                client_order_id=client_order_id,
                live_order_id=live_order_id,
                order_fields=order_fields,
                gate=gate,
                limits_lock=limits_lock,
            )
        finally:
            await self.limits.release_lock(limits_lock)

    async def _risk_check_and_submit(
        self,
        *,
        user_id: str,
        symbol: str,
        side: str,
        notional_usd: float,
        base_units: float | None,
        reference_price: float | None,
        approval_token: str | None,
        dry_run: bool,
        user_config: dict[str, Any],
        client_order_id: str,
        live_order_id: str,
        order_fields: dict[str, Any],
        gate: dict[str, Any],
        limits_lock: dict[str, Any] | None,
    ) -> dict[str, Any]:
        risk_decision = await self.lifecycle.risk_checked(
            user_id=user_id,
            symbol=symbol,
            side=side,
            notional_usd=notional_usd,
            user_config=user_config,
            live_order_id=live_order_id,
            dry_run=dry_run,
            reference_price=reference_price,
            limits=self.limits,
            limits_lock=limits_lock,
            base_units=base_units,
        )

        audit = await self._audit(
            {
                **order_fields,
                "gate": gate,
                "risk_decision": risk_decision,
                "status": (
                    "preflight_passed"
                    if gate.get("allowed") and risk_decision.get("decision") == "allow"
                    else "blocked"
                ),
            }
        )

        if not gate.get("allowed") or risk_decision.get("decision") != "allow":
            await self.lifecycle.blocked(
                live_order_id,
                "manual live order blocked by gate or risk",
                {"gate": gate, "risk_decision": risk_decision},
            )
            return {
                "success": False,
                "status": "blocked",
                "live_order_id": live_order_id,
                "audit": audit,
                "gate": gate,
                "risk_decision": risk_decision,
            }

        await self.lifecycle.approval_recorded(
            live_order_id=live_order_id,
            dry_run=dry_run,
            approval_token=approval_token,
        )

        # Proven under the limits lock, which is still held, so the position cannot change before submit.
        reduce_only_exit = bool(((risk_decision.get("metadata") or {}).get("live_limits") or {}).get("reduce_only_exit"))
        pre_submit = await self.lifecycle.pre_submit_checked(
            user_id=user_id,
            live_order_id=live_order_id,
            dry_run=dry_run,
            reduce_only_exit=reduce_only_exit,
        )
        if not pre_submit.get("allowed"):
            await self._audit(
                {
                    **audit,
                    "status": "pre_submit_blocked",
                    "pre_submit": pre_submit,
                }
            )
            return {
                "success": False,
                "status": "pre_submit_blocked",
                "live_order_id": live_order_id,
                "audit": audit,
                "gate": gate,
                "risk_decision": risk_decision,
                "pre_submit": pre_submit,
            }

        try:
            if side == "BUY":
                order = await self.adapter.place_market_buy(
                    symbol,
                    notional_usd,
                    client_order_id=client_order_id,
                    dry_run=dry_run,
                )
            else:
                order = await self.adapter.place_market_sell(
                    symbol,
                    float(base_units or 0.0),
                    client_order_id=client_order_id,
                    dry_run=dry_run,
                )
        except CoinbaseLiveOrderUnknownOutcome as exc:
            logger.error("live order %s outcome unknown after send: %s", live_order_id, type(exc).__name__)
            return await self._record_unknown_outcome(
                user_id=user_id,
                live_order_id=live_order_id,
                client_order_id=client_order_id,
                audit=audit,
                error=f"{type(exc).__name__}: {SUBMIT_UNKNOWN_MESSAGE}",
            )
        except CoinbaseLiveExecutionError as exc:
            logger.error("live order %s failed at the adapter: %s", live_order_id, type(exc).__name__)
            if exc.status is not None and 400 <= exc.status < 500:
                error = f"{type(exc).__name__}: {SUBMIT_REJECTED_MESSAGE} (HTTP {exc.status})"
                await self.lifecycle.rejected(live_order_id, error)
                status = "rejected"
            else:
                error = f"{type(exc).__name__}: {SUBMIT_ADAPTER_ERROR_MESSAGE}"
                await self.lifecycle.adapter_error(live_order_id, error)
                status = "adapter_error"
            await self._audit(
                {
                    **audit,
                    "status": status,
                    "error": error,
                }
            )
            raise

        await self.lifecycle.submitted(live_order_id, order, dry_run)

        reconciliation_requirement = await self.lifecycle.finalized_from_order(
            user_id=user_id,
            live_order_id=live_order_id,
            order=order,
            dry_run=dry_run,
        )

        live_ledger = None
        if not dry_run:
            live_ledger = await self._record_live_fill(user_id=user_id, live_order_id=live_order_id, order=order)

        await self._audit(
            {
                **audit,
                "status": order.get("status"),
                "order": order,
                "reconciliation_requirement": reconciliation_requirement,
                "live_ledger": live_ledger,
            }
        )

        return {
            "success": bool(order.get("success")),
            "status": order.get("status"),
            "live_order_id": live_order_id,
            "order": order,
            "audit": audit,
            "gate": gate,
            "risk_decision": risk_decision,
            "reconciliation_requirement": reconciliation_requirement,
            "live_ledger": live_ledger,
        }

    @staticmethod
    def live_ledger_halt_reason(live_order_id: str) -> str:
        return f"live ledger error {live_order_id}"

    def exchange_fill_from_order(self, order: dict[str, Any]) -> ExchangeFill | None:
        """The exchange trade behind a normalized live order response, or None when nothing is bookable yet.

        An adapter that reports no per-trade id (Coinbase Exchange's order response) books the order's
        cumulative fill once, under trade id "order:<exchange order id>", and only after the order is
        final; until then the order is unresolved and blocks new live orders anyway.
        """
        units = float(order.get("base_units") or 0.0)
        if units <= 0:
            return None
        trade_id = order.get("trade_id")
        if not trade_id:
            if order.get("status") not in FINAL_FILL_STATUSES:
                return None
            if order.get("order_id"):
                trade_id = f"order:{order['order_id']}"
            elif order.get("client_order_id"):
                trade_id = f"client_order:{order['client_order_id']}"
            else:
                raise LiveLedgerError("filled live order carries no exchange or client order id")
        # The exchange is part of the booked trade's unique identity, so it is always the adapter's own name, never
        # a value from the order dict, which a later replay of the same trade might spell differently.
        exchange = getattr(self.adapter, "adapter_name", None)
        if not isinstance(exchange, str) or not exchange.strip():
            raise LiveLedgerError("live adapter has no name to book its fills under")
        symbol = str(order.get("symbol") or "")
        quote_cost = float(order.get("notional_usd") or 0.0)
        price = float(order.get("filled_price") or 0.0) or quote_cost / units
        raw = order.get("raw_response") or {}
        return ExchangeFill(
            exchange=exchange,
            trade_id=str(trade_id),
            order_id=order.get("order_id"),
            client_order_id=order.get("client_order_id"),
            symbol=symbol,
            side=str(order.get("side") or "").upper(),
            price=price,
            base_units=units,
            quote_cost=quote_cost,
            fee_amount=float(order.get("fee_usd") or 0.0),
            fee_currency=str(order.get("fee_currency") or symbol_currencies(symbol)[1]),
            filled_at=str(order.get("filled_at") or raw.get("done_at") or self.utc_now()),
        )

    async def _record_live_fill(self, *, user_id: str, live_order_id: str, order: dict[str, Any]) -> dict[str, Any]:
        """Book a live order's fill in the member's live ledger.

        Any failure halts the member: the order is already final, so nothing else would book it again and the
        next order would run against a live book that is missing this fill.
        """
        try:
            fill = self.exchange_fill_from_order(order)
            if fill is None:
                return {"status": "nothing_to_record"}
            written = await LiveFillRecorderV2(self.db).record(user_id, fill, live_order_id)
        except Exception as exc:  # noqa: BLE001 - every booking failure must halt, not only LiveLedgerError
            # The raw text may carry connection strings or exchange URLs: it goes to the log only, never to Mongo,
            # alerts or the response.
            logger.exception("could not book the fill of live order %s", live_order_id)
            error = f"{type(exc).__name__}: {LIVE_LEDGER_ERROR_MESSAGE}"
            return await self._halt_for_live_ledger(user_id=user_id, live_order_id=live_order_id, error=error)
        return {"status": "recorded" if written else "already_recorded", "trade_id": fill.trade_id, "entries": len(written or [])}

    async def _halt_for_live_ledger(self, *, user_id: str, live_order_id: str, error: str) -> dict[str, Any]:
        halt = None
        try:
            halt = await self.lifecycle.pre_submit.create_halt(
                user_id=user_id,
                scope="user",
                reason=self.live_ledger_halt_reason(live_order_id),
                created_by="live_trading_service",
            )
        except Exception:  # noqa: BLE001 - best effort; the alert and the response still report the failure
            logger.exception("could not create the live ledger halt for order %s", live_order_id)
        try:
            await AlertService(self.db).emit(
                user_id,
                "live_ledger_error",
                "critical",
                f"Live order {live_order_id} filled but its fill could not be booked; live orders are halted until it is reconciled",
                {"live_order_id": live_order_id, "error": error, "halted": halt is not None},
            )
        except Exception:  # noqa: BLE001 - best effort
            logger.exception("could not alert on the live ledger failure for order %s", live_order_id)
        return {"status": "halted" if halt else "halt_failed", "error": error, "halt": halt}

    @staticmethod
    def unknown_outcome_halt_reason(live_order_id: str) -> str:
        return f"unknown order outcome {live_order_id}"

    async def _record_unknown_outcome(
        self,
        *,
        user_id: str,
        live_order_id: str,
        client_order_id: str,
        audit: dict[str, Any],
        error: str,
    ) -> dict[str, Any]:
        # Halt first: it is what keeps the next order away from the exchange.
        halt = await self.lifecycle.pre_submit.create_halt(
            user_id=user_id,
            scope="user",
            reason=self.unknown_outcome_halt_reason(live_order_id),
            created_by="live_trading_service",
        )
        await self.lifecycle.submit_unknown(live_order_id, error)
        recovery = LiveSubmitPolicyV2.recovery_action_for_ambiguous_submit(client_order_id)
        await self._audit({**audit, "status": "submit_unknown", "error": error, "recovery": recovery})
        await AlertService(self.db).emit(
            user_id,
            "live_order_submit_unknown",
            "critical",
            f"Live order {live_order_id} outcome is unknown; live orders are halted until it is resolved",
            {"live_order_id": live_order_id, "client_order_id": client_order_id, "error": error},
        )
        return {
            "success": False,
            "status": "submit_unknown",
            "live_order_id": live_order_id,
            "error": error,
            "halt": halt,
            "recovery": recovery,
            "audit": audit,
        }

    async def order_exchange(self, live_order_id: str) -> str:
        """The name of the adapter that placed the order, as recorded on its first transition.

        An order without one predates the record and was placed by the operator adapter (LEGACY_ORDER_EXCHANGE).
        """
        first = await self.db.live_order_transitions.find_one({"order_id": live_order_id, "sequence": 1}, {"_id": 0, "metadata": 1})
        exchange = ((first or {}).get("metadata") or {}).get("exchange")
        if exchange is None:
            return LEGACY_ORDER_EXCHANGE
        return str(exchange)

    async def resolve_unknown(
        self,
        user_id: str,
        live_order_id: str,
        *,
        adapter: Any = None,
        now: datetime | None = None,
        resolved_by: str | None = None,
    ) -> dict[str, Any]:
        """Settle a submit_unknown order by looking it up by client order id. Never re-submits.

        The lookup goes through the adapter of the exchange that placed the order: the operator adapter for its own
        orders, otherwise the adapter given (the worker opens one from the order owner's key). Without a matching
        adapter the order stays submit_unknown. Runs under the member's live_limits lock; when the lock cannot be taken
        the order stays submit_unknown. Only ExchangeAdapter.fetch_order_by_client_id is called on the adapter.
        """
        latest = await self.lifecycle.states.latest_transition(live_order_id)
        if not latest or latest.get("user_id") != user_id:
            return {"success": False, "status": "not_found", "live_order_id": live_order_id}
        if latest.get("state") != LiveOrderState.SUBMIT_UNKNOWN.value:
            return {"success": False, "status": "not_unknown", "live_order_id": live_order_id, "state": latest.get("state")}

        exchange = await self.order_exchange(live_order_id)
        if adapter is None and exchange == getattr(self.adapter, "adapter_name", None):
            adapter = self.adapter
        if adapter is None or getattr(adapter, "adapter_name", None) != exchange:
            # A member's key opens only in the worker, and an adapter of another exchange must never answer for this
            # order: it would not find it and the order would look never placed.
            await self._audit(
                {"user_id": user_id, "live_order_id": live_order_id, "client_order_id": latest.get("client_order_id"), "status": "resolve_deferred", "reason": "no adapter for the order's exchange", "exchange": exchange}
            )
            return {"success": False, "status": "submit_unknown", "live_order_id": live_order_id, "resolution": "no_adapter", "exchange": exchange}

        # Booking a fill changes the member's live usage, so it happens under the live_limits lock like an order's
        # own booking. A lock that cannot be taken leaves the order unresolved for the next attempt.
        limits_lock = await self.limits.acquire_lock(user_id)
        if not limits_lock.get("acquired"):
            await self._audit(
                {"user_id": user_id, "live_order_id": live_order_id, "client_order_id": latest.get("client_order_id"), "status": "resolve_deferred", "reason": "live limits lock busy"}
            )
            return {"success": False, "status": "submit_unknown", "live_order_id": live_order_id, "resolution": "limits_lock_busy"}
        try:
            return await self._resolve_unknown_locked(
                user_id,
                live_order_id,
                adapter=adapter,
                exchange=exchange,
                now=now or datetime.now(UTC),
                resolved_by=resolved_by or user_id,
            )
        finally:
            await self.limits.release_lock(limits_lock)

    async def _resolve_unknown_locked(
        self, user_id: str, live_order_id: str, *, adapter: Any, exchange: str, now: datetime, resolved_by: str
    ) -> dict[str, Any]:
        latest = await self.lifecycle.states.latest_transition(live_order_id)
        # Another resolve may have settled it while this one waited for the lock.
        if not latest or latest.get("state") != LiveOrderState.SUBMIT_UNKNOWN.value:
            return {"success": False, "status": "not_unknown", "live_order_id": live_order_id, "state": (latest or {}).get("state")}
        client_order_id = latest.get("client_order_id")
        symbol, side = latest["symbol"], latest["side"]
        base_audit = {"user_id": user_id, "live_order_id": live_order_id, "client_order_id": client_order_id, "exchange": exchange}

        def unresolved(resolution: str, **extra: Any) -> dict[str, Any]:
            return {"success": False, "status": "submit_unknown", "live_order_id": live_order_id, "resolution": resolution, **extra}

        try:
            # Only the lookup touches the exchange; it is bounded so the lock cannot lapse under it. The bookings below
            # are not cancelled midway: a half-booked order would be worse than a late one.
            result = await asyncio.wait_for(adapter.fetch_order_by_client_id(client_order_id, symbol), timeout=RESOLVE_LOOKUP_BUDGET_SECONDS)
        except AdapterFillsIncomplete as exc:
            error = f"{type(exc).__name__}: {RESOLVE_FILLS_INCOMPLETE_MESSAGE}"
            await self._fills_incomplete(base_audit, error)
            return unresolved("fills_incomplete", error=error)
        except TimeoutError:
            # asyncio.wait_for's budget ran out (a TimeoutError raised by the adapter itself lands here too). Unknown.
            logger.error("order lookup for unknown live order %s ran past its budget", live_order_id)
            error = f"TimeoutError: {RESOLVE_LOOKUP_TIMEOUT_MESSAGE}"
            await self._audit({**base_audit, "status": "resolve_lookup_failed", "error": error})
            await self._alert_if_unknown_too_long(user_id, live_order_id, latest, now)
            return unresolved("lookup_timeout", error=error)
        except Exception as exc:  # noqa: BLE001 - any lookup failure leaves the outcome unknown
            # The outcome is still unknown: keep the state and the halt.
            logger.error("order lookup for unknown live order %s failed: %s", live_order_id, type(exc).__name__)
            error = f"{type(exc).__name__}: {RESOLVE_LOOKUP_FAILED_MESSAGE}"
            await self._audit({**base_audit, "status": "resolve_lookup_failed", "error": error})
            await self._alert_if_unknown_too_long(user_id, live_order_id, latest, now)
            return unresolved("lookup_failed", error=error)

        reconciliation_requirement = None
        live_ledger = None
        if result is None:
            if not self._grace_over(latest.get("created_at"), now):
                await self._audit({**base_audit, "status": "resolve_deferred", "reason": "exchange has no such order yet; it fails only after 15 minutes"})
                return unresolved("not_found_yet")
            order = None
            status = LiveOrderState.FAILED.value
            await self.lifecycle.states.transition(
                order_id=live_order_id,
                next_state=status,
                reason="exchange has no order with this client order id 15 minutes on; nothing was placed",
                metadata={"client_order_id": client_order_id, "exchange": exchange},
            )
            await self._alert_member_and_admins(
                user_id,
                "live_order_unknown_not_found",
                f"Live order {live_order_id} was not found at the exchange 15 minutes after its outcome became unknown; it is marked failed",
                {"live_order_id": live_order_id, "client_order_id": client_order_id, "exchange": exchange},
            )
        else:
            if result.status not in FINAL_LOOKUP_STATUSES:
                await self._audit({**base_audit, "status": "resolve_deferred", "reason": "order not final at the exchange", "exchange_status": result.status})
                return unresolved("still_open", exchange_status=result.status)
            problem = self.fills_problem(result, exchange=exchange, symbol=symbol, side=side, client_order_id=client_order_id)
            if problem:
                await self._fills_incomplete(base_audit, f"{problem}: {RESOLVE_FILLS_INCOMPLETE_MESSAGE}")
                return unresolved("fills_incomplete", error=problem)
            order = self.order_from_result(result, symbol=symbol, side=side, exchange=exchange)
            status = result.status
            reconciliation_requirement = await self.lifecycle.finalized_from_order(user_id=user_id, live_order_id=live_order_id, order=order, dry_run=False)
            live_ledger = await self._record_fills(user_id=user_id, live_order_id=live_order_id, fills=result.fills)

        released = await self.lifecycle.pre_submit.release_halts(
            user_id=user_id,
            scope="user",
            released_by=resolved_by,
            reason=self.unknown_outcome_halt_reason(live_order_id),
        )
        await self._audit({**base_audit, "status": "submit_unknown_resolved", "resolved_status": status, "order": order, "live_ledger": live_ledger})
        return {
            "success": True,
            "status": status,
            "live_order_id": live_order_id,
            "order": order,
            "released_halts": released,
            "reconciliation_requirement": reconciliation_requirement,
            "live_ledger": live_ledger,
        }

    async def _alert_if_unknown_too_long(self, user_id: str, live_order_id: str, latest: dict[str, Any], now: datetime) -> None:
        """Alert the member and every admin, hourly, once an order whose lookup cannot settle it (unavailable,
        inconclusive or over its budget) has been unknown for UNKNOWN_NOT_FOUND_GRACE since it was submitted.

        The order went submit_unknown at its submit, so that transition's time is the submit time. Names the order id only.
        """
        if not self._grace_over(latest.get("created_at"), now):
            return
        await self._alert_member_and_admins(
            user_id,
            UNKNOWN_LOOKUP_INCONCLUSIVE_ALERT,
            f"Live order {live_order_id} has had an unknown outcome for over 15 minutes and the exchange cannot settle it yet; "
            "live orders stay blocked for this member until it is resolved",
            {"live_order_id": live_order_id},
        )

    @staticmethod
    def _grace_over(went_unknown_at: Any, now: datetime) -> bool:
        """Whether UNKNOWN_NOT_FOUND_GRACE has passed since the order went unknown. An unreadable time never has."""
        try:
            since = datetime.fromisoformat(str(went_unknown_at))
            if since.tzinfo is None or now.tzinfo is None:
                return False
            return now - since >= UNKNOWN_NOT_FOUND_GRACE
        except (TypeError, ValueError):
            return False

    @staticmethod
    def fills_problem(result: OrderResult, *, exchange: str, symbol: str, side: str, client_order_id: str | None) -> str | None:
        """Why the lookup's fills cannot be booked as this order's, or None when they can: every fill is this order's
        (exchange, symbol, side, order and client order id) and together they make up exactly its filled size."""
        if client_order_id and result.client_order_id and result.client_order_id != client_order_id:
            return "another client order id"
        if result.status == "rejected" and (result.filled_base > 0 or result.fills):
            return "a rejected order with fills"
        total = 0.0
        for fill in result.fills:
            if fill.exchange != exchange or fill.symbol != symbol or fill.side != side:
                return "a fill of another exchange, symbol or side"
            if fill.order_id and fill.order_id != result.order_id:
                return "a fill of another order"
            if fill.client_order_id != client_order_id:
                return "a fill without this order's client order id"
            total += float(fill.base_units)
        filled = float(result.filled_base)
        if not math.isfinite(total) or not math.isfinite(filled) or abs(total - filled) > FILL_TOTAL_TOLERANCE * max(1.0, filled):
            return "fills do not add up to the filled size"
        return None

    @staticmethod
    def order_from_result(result: OrderResult, *, symbol: str, side: str, exchange: str) -> dict[str, Any]:
        """The order dict the lifecycle and the live limits read (status, base_units, client_order_id...)."""
        quote_cost = sum(float(fill.quote_cost) for fill in result.fills)
        _, quote = symbol_currencies(symbol)
        return {
            "success": result.status == "filled",
            "order_id": result.order_id,
            "client_order_id": result.client_order_id,
            "status": result.status,
            "symbol": symbol,
            "side": side,
            "filled_price": float(result.average_price or 0.0),
            "base_units": float(result.filled_base),
            "notional_usd": round(quote_cost, 8),
            "fee_usd": round(sum(float(fill.fee_amount) for fill in result.fills if fill.fee_currency.upper() == quote), 8),
            "live_execution": True,
            "execution_adapter": exchange,
            "fills": [asdict(fill) for fill in result.fills],
        }

    async def _record_fills(self, *, user_id: str, live_order_id: str, fills: list[ExchangeFill]) -> dict[str, Any]:
        """Book a resolved order's fills. Each books once (the recorder skips a trade already there); any failure halts
        the member, as for an order's own booking."""
        if not fills:
            return {"status": "nothing_to_record"}
        written_entries = 0
        try:
            recorder = LiveFillRecorderV2(self.db)
            for fill in fills:
                written = await recorder.record(user_id, fill, live_order_id)
                written_entries += len(written or [])
        except Exception as exc:  # noqa: BLE001 - every booking failure must halt, not only LiveLedgerError
            logger.error("could not book the fills of live order %s: %s", live_order_id, type(exc).__name__)
            error = f"{type(exc).__name__}: {LIVE_LEDGER_ERROR_MESSAGE}"
            return await self._halt_for_live_ledger(user_id=user_id, live_order_id=live_order_id, error=error)
        trade_ids = [fill.trade_id for fill in fills]
        return {"status": "recorded" if written_entries else "already_recorded", "trade_id": trade_ids[0], "trade_ids": trade_ids, "entries": written_entries}

    async def _fills_incomplete(self, base_audit: dict[str, Any], error: str) -> None:
        """Nothing is booked from fills that do not make up the order; the order stays unknown and admins are told."""
        live_order_id = base_audit["live_order_id"]
        logger.error("fills of unknown live order %s do not add up; left unresolved", live_order_id)
        await self._audit({**base_audit, "status": "resolve_fills_incomplete", "error": error})
        await self._alert_member_and_admins(
            None,
            "live_order_fills_incomplete",
            f"Live order {live_order_id} was found but its fills do not make up its filled size; it stays unresolved and nothing was booked",
            {"live_order_id": live_order_id, "user_id": base_audit["user_id"], "exchange": base_audit.get("exchange"), "error": error},
        )

    async def _alert_member_and_admins(self, user_id: str | None, alert_type: str, message: str, context: dict[str, Any]) -> None:
        """A critical alert, deduplicated for an hour per order, to the member (when given) and every admin. Best effort."""
        try:
            await AlertService(self.db).emit_to_member_and_admins(
                user_id, alert_type, "critical", message, context, dedupe_seconds=ALERT_DEDUPE_SECONDS, dedupe_field="live_order_id"
            )
        except Exception as exc:  # noqa: BLE001 - best effort; the audit and the order state already record it
            logger.error("could not alert on live order %s: %s", context.get("live_order_id"), type(exc).__name__)

    async def list_audits(self, user_id: str, limit: int = 100):
        return await self.db.live_order_audits.find(
            {"user_id": user_id},
            {"_id": 0},
        ).sort("created_at", -1).limit(limit).to_list(limit)

    async def verify_audit_chain(self, user_id: str):
        return await self.audits.verify_user_chain(user_id)
