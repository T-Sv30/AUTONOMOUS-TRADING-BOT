"""Cumulative live limits: daily loss, daily notional, open exposure, orders per day and open orders.

Every non-dry-run live order is checked against these after its per-order checks. The operator sets the caps
(LIVE_MAX_* settings); a member may store lower values in bot_configs (live_max_*), never higher.

Accounting, all from the member's live ledger book and live orders:

- Daily loss is minus (realized + unrealized), floored at 0, since the latest 00:00 UTC.
  Realized is the realized_pnl of today's SELL_FILL entries (one per exchange trade; it already nets a
  quote-currency sell fee, and a base-currency sell fee through the fee coins' cost basis), minus today's
  quote-currency buy fees, which no other entry charges. A base-currency buy fee is not subtracted: it already
  shrank the units against the full cost basis, so the mark shows it. Unrealized is, per open position,
  units x the exchange's current bid - cost basis.
- Daily notional is the gross amount of today's live fills plus the pending notional of open orders that have
  passed their risk check: the requested notional minus what is already booked for that client order id, floored
  at 0 (the rest may still trade).
- Open exposure is the summed cost basis of open positions plus the pending notional of such buys.
- Orders today counts non-dry-run live orders of any outcome created since 00:00 UTC; open orders counts orders
  not in a terminal state (submit_unknown is open). The order being checked is left out of both and added
  as "+1" when comparing.

Anything that cannot be computed exactly fails closed with "usage_unavailable".

Read order: the open orders, then the fill transitions (R6), then the live book. Fills are booked after their order's
final transition, so a fill booked while usage() reads is seen as pending, as missing (R6 fails closed) or as booked,
and at worst counted twice, never not at all.

A reduce-only exit is a SELL no larger than the member's open live position in that symbol minus the units of their
other open (not final) sells in it. It skips the daily_loss check, and the pre-submit safety check waives the
daily-loss halt for it, so a position that is down more than the cap can still be closed. Every other limit still
applies. If the position or the open sells cannot be read exactly, the sell is not treated as reduce-only.
"""

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from services.alert_service import AlertService
from services.env_numbers_v2 import env_number
from services.execution_control_v2 import ExecutionControlV2
from services.ledger_service_v2 import LIVE_BOOK, LedgerServiceV2
from services.live_fill_recorder_v2 import UNITS_TOLERANCE, LiveFillRecorderV2, symbol_currencies
from services.live_order_audit_service_v2 import LiveOrderAuditServiceV2
from services.live_order_state_service_v2 import UNRESOLVED_STATES, LiveOrderState
from services.live_pre_submit_safety_service_v2 import (
    DAILY_LOSS_HALT_CREATED_BY,
    DAILY_LOSS_HALT_REASON,
    LivePreSubmitSafetyServiceV2,
)

logger = logging.getLogger(__name__)

# LiveLimits field -> operator setting. The member's own value is stored in bot_configs as "live_" + field.
LIMIT_SETTINGS = {
    "max_daily_loss_usd": "LIVE_MAX_DAILY_LOSS_USD",
    "max_daily_notional_usd": "LIVE_MAX_DAILY_NOTIONAL_USD",
    "max_open_exposure_usd": "LIVE_MAX_OPEN_EXPOSURE_USD",
    "max_orders_per_day": "LIVE_MAX_ORDERS_PER_DAY",
    "max_open_orders": "LIVE_MAX_OPEN_ORDERS",
}
BREACH_NAMES = ("daily_loss", "daily_notional", "open_exposure", "orders_per_day", "open_orders")
USAGE_UNAVAILABLE = "usage_unavailable"
USAGE_UNAVAILABLE_MESSAGE = "live usage could not be computed"
LIMITS_LOCK_TTL_SECONDS = 60
LIMITS_LOCK_WAIT_SECONDS = 30.0
LIMITS_LOCK_POLL_SECONDS = 0.05

# Open orders that have not yet passed a limit check; they are counted as open but carry no pending notional.
PRE_RISK_STATES = {LiveOrderState.REQUESTED.value, LiveOrderState.GATE_CHECKED.value}
# Transitions whose order may carry a fill that must be in the live book.
FILL_TRANSITION_STATES = [LiveOrderState.FILLED.value, LiveOrderState.PARTIALLY_FILLED.value, LiveOrderState.CANCELED.value]


class LiveLimitsError(RuntimeError):
    """Usage cannot be computed exactly; the check fails closed."""


def member_key(field: str) -> str:
    return f"live_{field}"


def day_start_of(now: datetime) -> datetime:
    return now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


def next_day_start(now: datetime) -> datetime:
    return day_start_of(now) + timedelta(days=1)


def parse_created_at(value: Any) -> datetime:
    parsed = LivePreSubmitSafetyServiceV2.parse_timestamp(value)
    if parsed is None:
        raise LiveLimitsError(f"live record has an unreadable created_at {value!r}")
    return parsed


def positive_number(value: Any) -> float | None:
    """The value as a finite positive float, or None."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


@dataclass(frozen=True)
class LiveLimits:
    max_daily_loss_usd: float
    max_daily_notional_usd: float
    max_open_exposure_usd: float
    max_orders_per_day: int
    max_open_orders: int

    @classmethod
    def operator_caps(cls, settings: Any = None) -> "LiveLimits":
        """The operator's caps: from a SettingsV2 when given, else read and validated from the environment now."""
        if settings is not None:
            return cls(**{field: getattr(settings, member_key(field)) for field in LIMIT_SETTINGS})
        return cls(**{field: env_number(name) for field, name in LIMIT_SETTINGS.items()})

    @classmethod
    def effective(cls, settings: Any, user_config: Mapping[str, Any] | None) -> "LiveLimits":
        """For each limit the lower of the operator cap and the member's own value; a value above the cap is clamped."""
        caps = cls.operator_caps(settings)
        user_config = user_config or {}
        values = {}
        for field in LIMIT_SETTINGS:
            cap = getattr(caps, field)
            member = positive_number(user_config.get(member_key(field)))
            value = cap if member is None else min(cap, member)
            values[field] = int(value) if isinstance(cap, int) else float(value)
        return cls(**values)

    @classmethod
    def above_cap(cls, settings: Any, values: Mapping[str, Any]) -> dict[str, float]:
        """Member values (keyed live_max_*) that exceed the operator cap, with the cap each exceeds."""
        caps = cls.operator_caps(settings)
        over = {}
        for field in LIMIT_SETTINGS:
            value = values.get(member_key(field))
            if value is not None and float(value) > getattr(caps, field):
                over[member_key(field)] = getattr(caps, field)
        return over


@dataclass(frozen=True)
class LiveUsage:
    day_start: str
    realized_pnl_usd: float
    unrealized_pnl_usd: float
    daily_loss_usd: float
    daily_notional_usd: float
    orders_today: int
    open_orders: int
    open_exposure_usd: float


@dataclass(frozen=True)
class LimitDecision:
    allowed: bool
    breached: list[str]
    usage: LiveUsage | None
    limits: LiveLimits | None = None
    reduce_only_exit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "breached": list(self.breached),
            "usage": asdict(self.usage) if self.usage else None,
            "limits": asdict(self.limits) if self.limits else None,
            "reduce_only_exit": self.reduce_only_exit,
        }


class LiveLimitsServiceV2:
    """Checks the cumulative live limits and applies breach effects (audit row, alert, daily-loss halt)."""

    def __init__(self, db, bid_for: Callable[[str], Awaitable[float]], settings: Any = None):
        self.db = db
        self.bid_for = bid_for
        self.settings = settings
        self.lock_wait_seconds = LIMITS_LOCK_WAIT_SECONDS
        self.control = ExecutionControlV2(db, lock_ttl_seconds=LIMITS_LOCK_TTL_SECONDS)
        self.safety = LivePreSubmitSafetyServiceV2(db)

    @staticmethod
    def lock_key(user_id: str) -> str:
        return f"live_limits:{user_id}"

    async def acquire_lock(self, user_id: str) -> dict[str, Any]:
        """Wait for this member's live_limits lock, up to lock_wait_seconds. A lock not acquired refuses the order."""
        key = self.lock_key(user_id)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.lock_wait_seconds
        while True:
            try:
                lock = await self.control.acquire_key_lock(key, fields={"user_id": user_id})
            except Exception as exc:  # noqa: BLE001 - a lock that cannot be taken refuses the order
                logger.exception("could not take the live limits lock for %s", user_id)
                return {"acquired": False, "key": key, "reason": f"live limits lock unavailable: {type(exc).__name__}"}
            if lock.get("acquired") or loop.time() >= deadline:
                return lock
            await asyncio.sleep(LIMITS_LOCK_POLL_SECONDS)

    async def release_lock(self, lock: dict[str, Any] | None) -> None:
        if not lock or not lock.get("acquired"):
            return
        try:
            await self.control.release_key_lock(lock["key"], lock["token"])
        except Exception:  # noqa: BLE001 - the lock expires after LIMITS_LOCK_TTL_SECONDS anyway
            logger.exception("could not release the live limits lock %s", lock.get("key"))

    async def _live_entries(self, user_id: str) -> list[dict[str, Any]]:
        return await LedgerServiceV2(self.db).book_entries(user_id, LIVE_BOOK)

    async def _fill_transitions(self, user_id: str) -> list[dict[str, Any]]:
        return await self.db.live_order_transitions.find(
            {"user_id": user_id, "state": {"$in": FILL_TRANSITION_STATES}}, {"_id": 0}
        ).to_list(None)

    async def _assert_fills_booked(self, user_id: str, booked_client_ids: set[str]) -> None:
        self._check_fills_booked(await self._fill_transitions(user_id), booked_client_ids)

    @staticmethod
    def _check_fills_booked(transitions: list[dict[str, Any]], booked_client_ids: set[str]) -> None:
        """R6: a live order that ended with a fill but has no live-book entry means the book is missing a fill."""
        for transition in transitions:
            metadata = transition.get("metadata") or {}
            order = metadata.get("order") or {}
            if metadata.get("dry_run") or order.get("status") == "dry_run":
                continue
            filled_units = float(order.get("base_units") or 0.0)
            if transition.get("state") != LiveOrderState.FILLED.value and filled_units <= 0:
                continue
            client_order_id = order.get("client_order_id") or transition.get("client_order_id")
            if not client_order_id or client_order_id not in booked_client_ids:
                raise LiveLimitsError(f"live order {transition.get('order_id')} filled but its fill is not in the live book")

    async def _bid(self, symbol: str) -> float:
        bid = positive_number(await self.bid_for(symbol))
        if bid is None:
            raise LiveLimitsError(f"no usable bid for {symbol}")
        return bid

    async def reduce_only_exit(
        self, user_id: str, symbol: str, side: str, base_units: Any, *, exclude_order_id: str | None = None
    ) -> bool:
        """Whether this order is a SELL of at most the member's live position in symbol minus their other open sells.

        Fails closed: any read error, an unbooked fill, or an open sell of unknown size gives False.
        """
        if str(side).upper().strip() != "SELL":
            return False
        units = positive_number(base_units)
        if units is None:
            return False
        try:
            symbol_key = str(symbol).upper().strip()
            entries = await self._live_entries(user_id)
            await self._assert_fills_booked(user_id, {entry["client_order_id"] for entry in entries if entry.get("client_order_id")})
            held = float(LiveFillRecorderV2._position_from([entry for entry in entries if entry.get("symbol") == symbol_key])["base_units"])
            query: dict[str, Any] = {
                "user_id": user_id,
                "is_latest": True,
                "state": {"$in": sorted(UNRESOLVED_STATES)},
                "symbol": symbol_key,
                "side": "SELL",
            }
            if exclude_order_id:
                query["order_id"] = {"$ne": exclude_order_id}
            open_sells = await self.db.live_order_transitions.find(query, {"_id": 0}).to_list(None)
            reserved = 0.0
            for order in open_sells:
                size = positive_number(order.get("base_units"))
                if size is None:
                    raise LiveLimitsError(f"open live sell {order.get('order_id')} has no readable size")
                reserved += size
            free = held - reserved
            if not math.isfinite(free):
                raise LiveLimitsError("free live position is not a finite number")
        except Exception as exc:  # noqa: BLE001 - a position that cannot be read is never reduce-only
            logger.warning("live position unavailable for a reduce-only check of %s: %s: %s", user_id, type(exc).__name__, exc)
            return False
        return round(units, 12) <= round(free, 12)

    async def usage(self, user_id: str, now: datetime, *, exclude_order_id: str | None = None) -> LiveUsage:
        day_start = day_start_of(now)
        day_start_iso = day_start.isoformat()

        # Orders before the live book: see the module docstring.
        open_query: dict[str, Any] = {"user_id": user_id, "is_latest": True, "state": {"$in": sorted(UNRESOLVED_STATES)}}
        today_query: dict[str, Any] = {"user_id": user_id, "sequence": 1, "created_at": {"$gte": day_start_iso}}
        if exclude_order_id:
            open_query["order_id"] = {"$ne": exclude_order_id}
            today_query["order_id"] = {"$ne": exclude_order_id}
        open_orders = await self.db.live_order_transitions.find(open_query, {"_id": 0}).to_list(None)
        created_today = await self.db.live_order_transitions.find(today_query, {"_id": 0}).to_list(None)
        fill_transitions = await self._fill_transitions(user_id)

        entries = await self._live_entries(user_id)
        booked_client_ids = {entry["client_order_id"] for entry in entries if entry.get("client_order_id")}
        self._check_fills_booked(fill_transitions, booked_client_ids)

        booked_notional: dict[str, float] = {}
        for entry in entries:
            if entry.get("event_type") in ("BUY_FILL", "SELL_FILL") and entry.get("client_order_id"):
                client_order_id = entry["client_order_id"]
                booked_notional[client_order_id] = booked_notional.get(client_order_id, 0.0) + float(entry.get("amount_usd") or 0.0)

        realized = 0.0
        filled_notional_today = 0.0
        by_symbol: dict[str, list[dict[str, Any]]] = {}
        for entry in entries:
            symbol = entry.get("symbol")
            if not symbol:
                raise LiveLimitsError("live ledger entry without a symbol")
            by_symbol.setdefault(symbol, []).append(entry)
            if parse_created_at(entry.get("created_at")) < day_start:
                continue
            event_type = entry.get("event_type")
            if event_type == "SELL_FILL":
                realized += float(entry.get("realized_pnl") or 0.0)
                filled_notional_today += float(entry.get("amount_usd") or 0.0)
            elif event_type == "BUY_FILL":
                filled_notional_today += float(entry.get("amount_usd") or 0.0)
                fee_currency = str((((entry.get("metadata") or {}).get("order") or {}).get("fill") or {}).get("fee_currency") or "")
                # Only a base-currency fee is already in the position; an unknown currency counts as a loss.
                if fee_currency.upper() != symbol_currencies(symbol)[0]:
                    realized -= float(entry.get("fee_usd") or 0.0)

        unrealized = 0.0
        exposure = 0.0
        for symbol, symbol_entries in sorted(by_symbol.items()):
            position = LiveFillRecorderV2._position_from(symbol_entries)
            if position["base_units"] < -UNITS_TOLERANCE:
                raise LiveLimitsError(f"live position in {symbol} is negative")
            if position["base_units"] <= UNITS_TOLERANCE:
                continue
            bid = await self._bid(symbol)
            unrealized += bid * position["base_units"] - position["cost_basis"]
            exposure += position["cost_basis"]

        pending_notional = 0.0
        pending_buys = 0.0
        for order in open_orders:
            if order.get("state") in PRE_RISK_STATES:
                continue
            # What is booked has traded and is counted above; only the rest of the request may still trade.
            notional = max(0.0, float(order.get("notional_usd") or 0.0) - booked_notional.get(order.get("client_order_id"), 0.0))
            pending_notional += notional
            if str(order.get("side") or "").upper() == "BUY":
                pending_buys += notional
        orders_today = sum(1 for order in created_today if not (order.get("metadata") or {}).get("dry_run"))

        values = (realized, unrealized, filled_notional_today, pending_notional, exposure, pending_buys)
        if not all(math.isfinite(value) for value in values):
            raise LiveLimitsError("live usage is not a finite number")
        return LiveUsage(
            day_start=day_start_iso,
            realized_pnl_usd=round(realized, 8),
            unrealized_pnl_usd=round(unrealized, 8),
            daily_loss_usd=round(max(0.0, -(realized + unrealized)), 8),
            daily_notional_usd=round(filled_notional_today + pending_notional, 8),
            orders_today=orders_today,
            open_orders=len(open_orders),
            open_exposure_usd=round(exposure + pending_buys, 8),
        )

    @staticmethod
    def breaches(limits: LiveLimits, usage: LiveUsage, side: str, notional_usd: float, *, reduce_only_exit: bool = False) -> list[str]:
        notional = float(notional_usd)
        breached = []
        if not reduce_only_exit and usage.daily_loss_usd >= limits.max_daily_loss_usd:
            breached.append("daily_loss")
        if usage.daily_notional_usd + notional > limits.max_daily_notional_usd:
            breached.append("daily_notional")
        if str(side).upper() == "BUY" and usage.open_exposure_usd + notional > limits.max_open_exposure_usd:
            breached.append("open_exposure")
        if usage.orders_today + 1 > limits.max_orders_per_day:
            breached.append("orders_per_day")
        if usage.open_orders + 1 > limits.max_open_orders:
            breached.append("open_orders")
        return breached

    async def check(
        self,
        user_id: str,
        symbol: str,
        side: str,
        notional_usd: float,
        now: datetime,
        *,
        user_config: Mapping[str, Any] | None = None,
        exclude_order_id: str | None = None,
        base_units: Any = None,
    ) -> LimitDecision:
        """base_units is the sell's size; with it a reduce-only exit (see the module docstring) skips daily_loss."""
        limits = None
        try:
            if user_config is None:
                user_config = await self.db.bot_configs.find_one({"user_id": user_id}, {"_id": 0}) or {}
            limits = LiveLimits.effective(self.settings, user_config)
            usage = await self.usage(user_id, now, exclude_order_id=exclude_order_id)
            notional = positive_number(notional_usd)
            if notional is None:
                raise LiveLimitsError("order notional must be a positive number")
        except Exception as exc:  # noqa: BLE001 - any failure to compute usage fails closed
            # The raw text may carry exchange URLs or parameters: it goes to the log only, never to Mongo or alerts.
            logger.exception("live limits usage unavailable for %s", user_id)
            decision = LimitDecision(allowed=False, breached=[USAGE_UNAVAILABLE], usage=None, limits=limits)
            error = f"{type(exc).__name__}: {USAGE_UNAVAILABLE_MESSAGE}"
            await self._record_breach(user_id, symbol, side, notional_usd, now, decision, exclude_order_id, error=error)
            return decision
        reduce_only = await self.reduce_only_exit(user_id, symbol, side, base_units, exclude_order_id=exclude_order_id)
        breached = self.breaches(limits, usage, side, notional, reduce_only_exit=reduce_only)
        decision = LimitDecision(allowed=not breached, breached=breached, usage=usage, limits=limits, reduce_only_exit=reduce_only)
        if breached:
            await self._record_breach(user_id, symbol, side, notional, now, decision, exclude_order_id)
        if reduce_only:
            await self._record_reduce_only_exit(user_id, symbol, notional, base_units, decision, exclude_order_id)
        return decision

    async def _record_reduce_only_exit(
        self, user_id: str, symbol: str, notional_usd: float, base_units: Any, decision: LimitDecision, live_order_id: str | None
    ) -> None:
        """Audit every reduce-only exit, marking whether it was let past a daily loss over the cap. Best effort."""
        daily_loss_waived = bool(decision.usage and decision.limits and decision.usage.daily_loss_usd >= decision.limits.max_daily_loss_usd)
        try:
            await LiveOrderAuditServiceV2(self.db).append(
                {
                    "user_id": user_id,
                    "status": "live_limit_reduce_only_exit",
                    "reduce_only_exit": True,
                    "daily_loss_waived": daily_loss_waived,
                    "symbol": symbol,
                    "side": "SELL",
                    "notional_usd": notional_usd,
                    "base_units": base_units,
                    "live_order_id": live_order_id,
                    **decision.to_dict(),
                }
            )
        except Exception:  # noqa: BLE001
            logger.exception("could not audit the reduce-only exit for %s", user_id)

    async def _daily_loss_halt(self, user_id: str, now: datetime) -> dict[str, Any] | None:
        """One member-scoped halt per UTC day; it lapses at the next 00:00 UTC unless an admin releases it first."""
        expires_at = next_day_start(now).isoformat()
        existing = await self.db.live_halts.find_one(
            {
                "scope": "user",
                "user_id": user_id,
                "active": True,
                "reason": DAILY_LOSS_HALT_REASON,
                "created_by": DAILY_LOSS_HALT_CREATED_BY,
                "expires_at": expires_at,
            },
            {"_id": 0},
        )
        if existing:
            return existing
        return await self.safety.create_halt(
            user_id=user_id, scope="user", reason=DAILY_LOSS_HALT_REASON, created_by=DAILY_LOSS_HALT_CREATED_BY, expires_at=expires_at
        )

    async def _record_breach(
        self,
        user_id: str,
        symbol: str,
        side: str,
        notional_usd: Any,
        now: datetime,
        decision: LimitDecision,
        live_order_id: str | None,
        error: str | None = None,
    ) -> None:
        """Halt on a daily loss, then write the audit row and the alert. Each is best effort: the order is refused regardless."""
        halt = None
        if "daily_loss" in decision.breached:
            try:
                halt = await self._daily_loss_halt(user_id, now)
            except Exception:  # noqa: BLE001
                logger.exception("could not create the daily loss halt for %s", user_id)
        details = {
            "symbol": symbol,
            "side": str(side).upper(),
            "notional_usd": notional_usd,
            "live_order_id": live_order_id,
            **decision.to_dict(),
            "halt_expires_at": (halt or {}).get("expires_at"),
        }
        if error:
            details["error"] = error
        try:
            await LiveOrderAuditServiceV2(self.db).append({"user_id": user_id, "status": "live_limit_breached", **details})
        except Exception:  # noqa: BLE001
            logger.exception("could not audit the live limit breach for %s", user_id)
        severe = "daily_loss" in decision.breached or USAGE_UNAVAILABLE in decision.breached
        message = f"Live order refused: live limits breached ({', '.join(decision.breached)})"
        if halt:
            message += f"; live orders are halted until {halt['expires_at']}"
        try:
            await AlertService(self.db).emit(user_id, "live_limit_breached", "critical" if severe else "warning", message, details)
        except Exception:  # noqa: BLE001
            logger.exception("could not alert on the live limit breach for %s", user_id)
