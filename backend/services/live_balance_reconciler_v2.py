"""Worker-side balance-to-ledger reconciliation (M3 task 8), every 15 minutes, for members with an open live position.

For each base asset of a member's live book it compares the exchange's balance with the book's units:

- coinbase_advanced and kraken: per member, through an adapter opened from that member's own active key
  (CredentialLoaderV2.adapter_for(member, exchange)), closed again after the one balance read;
- coinbase_exchange_v2, the operator's one shared account, which holds every member's operator-placed positions
  together: its balance of each asset is compared with the SUM of all members' live units there. A shortfall there
  cannot be put on one member, so it halts every member holding that asset there.

Only a shortfall counts: the exchange holding less than the book by more than both GAP_TOLERANCE_BASE units and
GAP_TOLERANCE_PCT of the book. It creates a member-scoped live_balance_gap halt with no expiry (only an admin can
release it: a member releases only halts they placed themselves), writes a reconciliation requirement, and alerts
the member and every admin. Holdings above the book (the member's own coins, say) are recorded as external_balance
and allowed.

A balance that cannot be read (an owner key that cannot be opened, an exchange failure, a read past its budget, or a
live_limits lock held by an order being placed) is never "no gap": it never halts, and from the third failure in a
row it alerts the member and every admin, hourly. The balance and the book are read under the members' live_limits
locks, as every live booking is, so a fill booked between the two reads cannot look like a gap.

One member's failure never stops the others. Logs, alerts, records and results name exception classes only; the
reconciler never places an order and reads the ledger only through LedgerServiceV2.
"""

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from pymongo import ReturnDocument

from services.alert_service import AlertService
from services.ccxt_adapter_v2 import SUPPORTED as MEMBER_KEY_EXCHANGES
from services.coinbase_live_execution_adapter_v2 import CoinbaseLiveExecutionAdapterV2
from services.ledger_service_v2 import LedgerServiceV2
from services.live_fill_recorder_v2 import UNITS_TOLERANCE, symbol_currencies
from services.live_limits_v2 import LiveLimitsServiceV2
from services.live_pre_submit_safety_service_v2 import LivePreSubmitSafetyServiceV2

logger = logging.getLogger(__name__)

GAP_TOLERANCE_BASE = 1e-8
GAP_TOLERANCE_PCT = 0.005
RECONCILE_INTERVAL_SECONDS = 900
FETCH_FAILURES_BEFORE_ALERT = 3
ALERT_DEDUPE_SECONDS = 3600
# Balance reads run under the members' live_limits locks (60 s TTL): a short wait for each lock, and a bounded read.
LOCK_WAIT_SECONDS = 5.0
FETCH_TIMEOUT_SECONDS = 30.0

OPERATOR_EXCHANGE = CoinbaseLiveExecutionAdapterV2.adapter_name
GAP_HALT_REASON = "live_balance_gap"
GAP_HALT_CREATED_BY = "live_balance_reconciler"
BALANCE_GAP_ALERT = "live_balance_gap"
BALANCE_UNAVAILABLE_ALERT = "live_balance_unavailable"
REQUIREMENT_REASON = "exchange balance below the live ledger; reconcile before the halt is released"


class LiveLimitsLockBusy(Exception):
    """A member's live_limits lock is held (an order is being placed or booked): the balance is not read now."""


class NoCredentialOpener(Exception):
    """This worker holds no credential private key, so no member key can be opened."""


class UnrecognizedExchange(Exception):
    """The live book names an exchange this reconciler cannot read balances from."""


@dataclass
class CheckGroup:
    """One balance read: one member on a member-key exchange, or every member on the operator account."""

    exchange: str | None
    user_ids: list[str]
    # asset -> member -> book units (positive only)
    holdings: dict[str, dict[str, float]] = field(default_factory=dict)


def _unlocked_bid(symbol: str) -> float:
    raise RuntimeError("the balance reconciler takes live_limits locks only; it never checks limits")


class LiveBalanceReconcilerV2:
    def __init__(
        self,
        db: Any,
        loader: Any = None,
        operator_adapter: Any = None,
        *,
        lock_wait_seconds: float = LOCK_WAIT_SECONDS,
        fetch_timeout_seconds: float = FETCH_TIMEOUT_SECONDS,
    ):
        """loader is the worker's CredentialLoaderV2, or None when this process holds no credential private key.
        operator_adapter reads the operator account's balances (CoinbaseLiveExecutionAdapterV2.fetch_balances)."""
        self.db = db
        self.loader = loader
        self.operator_adapter = operator_adapter
        self.ledger = LedgerServiceV2(db)
        self.safety = LivePreSubmitSafetyServiceV2(db)
        self.limits = LiveLimitsServiceV2(db, _unlocked_bid)
        self.limits.lock_wait_seconds = lock_wait_seconds
        self.fetch_timeout_seconds = fetch_timeout_seconds

    # -- the pass ------------------------------------------------------------------------------------------------

    async def run_once(self, now: datetime | None = None) -> list[dict[str, Any]]:
        """Check every member with an open live position once. Returns one result per balance read; nothing raises
        for one member."""
        now = now or datetime.now(UTC)
        results = []
        for group in self._groups(await self.ledger.live_book_units()):
            try:
                results.append(await self._check(group, now))
            except Exception as exc:  # noqa: BLE001 - one member's failure never stops the others
                error = type(exc).__name__
                logger.error("live balance check on %s failed: %s", group.exchange, error)
                results.append(await self._failed(group, now, error, status="error"))
        return results

    @staticmethod
    def _groups(units: dict[tuple[str, str | None, str], float]) -> list[CheckGroup]:
        groups = []
        for exchange in sorted({key[1] for key in units}, key=lambda name: (name is None, str(name))):
            holdings = _holdings(units, exchange)
            members = sorted({user_id for per_member in holdings.values() for user_id in per_member})
            if not members:
                continue
            if exchange == OPERATOR_EXCHANGE:
                groups.append(CheckGroup(exchange, members, holdings))
                continue
            for user_id in members:
                own = {asset: {user_id: per_member[user_id]} for asset, per_member in holdings.items() if user_id in per_member}
                groups.append(CheckGroup(exchange, [user_id], own))
        return groups

    async def _check(self, group: CheckGroup, now: datetime) -> dict[str, Any]:
        locks: list[dict[str, Any]] = []
        try:
            for user_id in group.user_ids:  # sorted, so two reconcilers never wait on each other in a cycle
                lock = await self.limits.acquire_lock(user_id)
                if not lock.get("acquired"):
                    raise LiveLimitsLockBusy()
                locks.append(lock)
            balances = await self._balances(group)
            # Re-read the book under the locks: no booking can run between it and the balance read.
            current = CheckGroup(group.exchange, group.user_ids, _holdings(await self.ledger.live_book_units(group.user_ids), group.exchange))
        except Exception as exc:  # noqa: BLE001 - a balance that cannot be read is never "no gap"
            error = getattr(exc, "error_class", None) or type(exc).__name__
            logger.warning("live balance read on %s failed: %s", group.exchange, error)
            return await self._failed(group, now, str(error))
        finally:
            for lock in locks:
                await self.limits.release_lock(lock)
        await self._reset_failures(group)
        return await self._compare_and_act(current, balances, now)

    async def _balances(self, group: CheckGroup) -> dict[str, float]:
        if group.exchange == OPERATOR_EXCHANGE:
            if self.operator_adapter is None:
                raise NoCredentialOpener()
            return _upper(await asyncio.wait_for(self.operator_adapter.fetch_balances(), timeout=self.fetch_timeout_seconds))
        if group.exchange not in MEMBER_KEY_EXCHANGES:
            raise UnrecognizedExchange()
        if self.loader is None:
            raise NoCredentialOpener()
        [user_id] = group.user_ids
        adapter = await self.loader.adapter_for(user_id, group.exchange)
        try:
            return _upper(await asyncio.wait_for(adapter.fetch_balances(), timeout=self.fetch_timeout_seconds))
        finally:
            try:
                await adapter.close()
            except Exception as exc:  # noqa: BLE001 - the adapter is dropped either way
                logger.warning("could not close a balance adapter on %s: %s", group.exchange, type(exc).__name__)

    # -- comparison and effects ----------------------------------------------------------------------------------

    async def _compare_and_act(self, group: CheckGroup, balances: dict[str, float], now: datetime) -> dict[str, Any]:
        assets = []
        halted: set[str] = set()
        for asset in sorted(group.holdings):
            members = group.holdings[asset]
            book_units = round(sum(members.values()), 12)
            exchange_units = float(balances.get(asset, 0.0) or 0.0)
            difference = round(book_units - exchange_units, 12)
            shortfall = max(0.0, difference)
            gap = shortfall > GAP_TOLERANCE_BASE and shortfall > GAP_TOLERANCE_PCT * book_units
            assets.append(
                {
                    "asset": asset,
                    "book_units": book_units,
                    "exchange_units": exchange_units,
                    "shortfall": shortfall,
                    "external_balance": max(0.0, -difference),
                    "gap": gap,
                    "members": sorted(members),
                }
            )
            if gap:
                halted.update(members)
        status = "gap" if halted else "ok"
        result = {
            "status": status,
            "exchange": group.exchange,
            "user_ids": list(group.user_ids),
            "assets": assets,
            "halted_user_ids": sorted(halted),
            "checked_at": now.isoformat(),
        }
        # live_balance_reconciliations is an internal collection, not member-readable: it keeps the full group detail.
        await self.db.live_balance_reconciliations.insert_one(dict(result))  # copy: insert_one adds an ObjectId _id
        if halted:
            halted_sorted = sorted(halted)
            is_shared = group.exchange == OPERATOR_EXCHANGE
            admin_fields = ("asset", "book_units", "exchange_units", "shortfall")
            gap_rows = [row for row in assets if row["gap"]]
            admin_assets = [{key: row[key] for key in admin_fields} for row in gap_rows]
            # Each member gets their own copy: only their own id, their own assets, and their own book units;
            # a shared-account shortfall is flagged, but the group totals never reach a member.
            for user_id in halted_sorted:
                own = [
                    {"asset": row["asset"], "book_units": round(group.holdings[row["asset"]][user_id], 12)}
                    for row in gap_rows
                    if user_id in row["members"]
                ]
                await self._halt(user_id, group.exchange, own, now)
                for own_row in own:
                    member_context = {
                        "exchange": group.exchange,
                        "user_id": user_id,
                        "asset": own_row["asset"],
                        "book_units": own_row["book_units"],
                        "shared_account_shortfall": is_shared,
                    }
                    await self._alert_member(
                        user_id,
                        BALANCE_GAP_ALERT,
                        self._member_gap_message(group.exchange, own_row["asset"]),
                        member_context,
                    )
            admin_message = (
                f"The {group.exchange} balance of {', '.join(row['asset'] for row in admin_assets)} is below the live "
                f"ledger; live orders are halted for {len(halted_sorted)} member(s) until an admin releases them"
            )
            await self._alert_admins(
                BALANCE_GAP_ALERT,
                admin_message,
                {"exchange": group.exchange, "user_ids": halted_sorted, "assets": admin_assets},
            )
        return result

    @staticmethod
    def _member_gap_message(exchange: str | None, asset: str) -> str:
        return (
            f"Your {exchange} balance for {asset} is below the live ledger; your live orders on {exchange} are "
            "halted until an admin releases them"
        )

    async def _halt(self, user_id: str, exchange: str | None, gaps: list[dict[str, Any]], now: datetime) -> None:
        """One active live_balance_gap halt per member, with no expiry, and one pending reconciliation requirement per
        member and exchange."""
        existing = await self.db.live_halts.find_one(
            {"scope": "user", "user_id": user_id, "active": True, "reason": GAP_HALT_REASON, "created_by": GAP_HALT_CREATED_BY}, {"_id": 0}
        )
        if not existing:
            await self.safety.create_halt(user_id=user_id, scope="user", reason=GAP_HALT_REASON, created_by=GAP_HALT_CREATED_BY)
        requirements = self.db.live_post_submit_reconciliation_requirements
        pending = await requirements.find_one({"user_id": user_id, "kind": GAP_HALT_REASON, "exchange": exchange, "status": "pending"}, {"_id": 0})
        if pending:
            return
        # The same record the post-submit path writes. It concerns no one order: its live_order_id is its own id, so
        # it stays unique and can be resolved through the existing requirement route.
        await requirements.insert_one(
            {
                "user_id": user_id,
                "live_order_id": f"{GAP_HALT_REASON}:{uuid.uuid4().hex}",
                "kind": GAP_HALT_REASON,
                "exchange": exchange,
                "assets": gaps,
                "required": True,
                "status": "pending",
                "reason": REQUIREMENT_REASON,
                "created_at": now.isoformat(),
            }
        )

    async def _alert_member(self, user_id: str, alert_type: str, message: str, context: dict[str, Any]) -> None:
        """One critical alert to a single member, deduplicated hourly on exchange:asset:user_id (gap) or exchange:user_id
        (unavailable). Member-facing: never carries other members' ids, the summed book, or the operator totals.
        Best effort."""
        asset = context.get("asset")
        key_tail = f":{asset}" if asset else ""
        context = {**context, "check_key": f"{context.get('exchange')}{key_tail}:{user_id}"}
        try:
            alerts = AlertService(self.db)
            await alerts.emit(user_id, alert_type, "critical", message, context, dedupe_seconds=ALERT_DEDUPE_SECONDS, dedupe_field="check_key")
        except Exception as exc:  # noqa: BLE001 - the halt and the records stand either way
            logger.error("could not alert member %s on a live balance check on %s: %s", user_id, context.get("exchange"), type(exc).__name__)

    async def _alert_admins(self, alert_type: str, message: str, context: dict[str, Any]) -> None:
        """One critical alert to every admin, with the full group context, deduplicated hourly on
        exchange:sorted(user_ids). Best effort. An admin who is also one of the halted members gets this admin copy in
        addition to their own member copy: that way the admin inbox always carries the group picture."""
        user_ids = list(context.get("user_ids") or [])
        context = {**context, "check_key": f"{context.get('exchange')}:{','.join(user_ids)}"}
        try:
            alerts = AlertService(self.db)
            for admin_id in await alerts.admin_ids():
                await alerts.emit(admin_id, alert_type, "critical", message, context, dedupe_seconds=ALERT_DEDUPE_SECONDS, dedupe_field="check_key")
        except Exception as exc:  # noqa: BLE001 - the halt and the records stand either way
            logger.error("could not alert admins on a live balance check on %s: %s", context.get("exchange"), type(exc).__name__)

    # -- failures ------------------------------------------------------------------------------------------------

    async def _failed(self, group: CheckGroup, now: datetime, error: str, *, status: str = "fetch_failed") -> dict[str, Any]:
        """Count one failed read for each member of the group; from the third in a row, alert. Never halts.

        Member and admin alerts carry different contexts: a member sees only their own id and their own failure count,
        and the admin alert carries the whole group (every member on an unreadable operator account)."""
        alerting: list[tuple[str, int]] = []
        worst = 0
        for user_id in group.user_ids:
            try:
                counter = await self.db.live_balance_fetch_failures.find_one_and_update(
                    {"user_id": user_id, "exchange": group.exchange},
                    {"$inc": {"consecutive_failures": 1}, "$set": {"last_error": error, "last_failed_at": now.isoformat()}},
                    upsert=True,
                    return_document=ReturnDocument.AFTER,
                    projection={"_id": 0},
                )
            except Exception as exc:  # noqa: BLE001 - best effort; the next pass counts again
                logger.error("could not record a failed live balance check on %s: %s", group.exchange, type(exc).__name__)
                continue
            failures = int((counter or {}).get("consecutive_failures", 0) or 0)
            if failures >= FETCH_FAILURES_BEFORE_ALERT:
                alerting.append((user_id, failures))
                worst = max(worst, failures)
        if alerting:
            for user_id, failures in alerting:
                await self._alert_member(
                    user_id,
                    BALANCE_UNAVAILABLE_ALERT,
                    f"Your {group.exchange} balance could not be checked against the live ledger {failures} times in a "
                    f"row ({error}); it is not known to match",
                    {"exchange": group.exchange, "user_id": user_id, "error": error, "consecutive_failures": failures},
                )
            await self._alert_admins(
                BALANCE_UNAVAILABLE_ALERT,
                f"The {group.exchange} balance could not be checked against the live ledger {worst} times in a row ({error}); "
                "it is not known to match",
                {"exchange": group.exchange, "user_ids": [user_id for user_id, _ in alerting], "error": error, "consecutive_failures": worst},
            )
        return {"status": status, "exchange": group.exchange, "user_ids": list(group.user_ids), "error": error, "checked_at": now.isoformat()}

    async def _reset_failures(self, group: CheckGroup) -> None:
        for user_id in group.user_ids:
            await self.db.live_balance_fetch_failures.update_many(
                {"user_id": user_id, "exchange": group.exchange, "consecutive_failures": {"$gt": 0}}, {"$set": {"consecutive_failures": 0}}
            )


def _holdings(units: dict[tuple[str, str | None, str], float], exchange: str | None) -> dict[str, dict[str, float]]:
    """asset -> member -> live book units on this exchange, open positions only."""
    summed: dict[tuple[str, str], float] = {}
    for (user_id, entry_exchange, symbol), value in units.items():
        if entry_exchange != exchange:
            continue
        key = (symbol_currencies(symbol)[0], user_id)
        summed[key] = summed.get(key, 0.0) + value
    holdings: dict[str, dict[str, float]] = {}
    for (asset, user_id), value in summed.items():
        if value > UNITS_TOLERANCE:
            holdings.setdefault(asset, {})[user_id] = round(value, 12)
    return holdings


def _upper(balances: dict[str, float]) -> dict[str, float]:
    totals: dict[str, float] = {}
    for currency, amount in (balances or {}).items():
        key = str(currency).upper()
        totals[key] = totals.get(key, 0.0) + float(amount or 0.0)
    return totals
