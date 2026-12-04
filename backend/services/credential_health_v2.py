"""Worker-side re-check of stored exchange keys, with the owner-approved three-tier failure policy.

| Finding                                   | Credential                                     | Member's bot      | Alerts                       |
| key gained withdraw or transfer rights    | suspended, reason "can_withdraw"               | stopped now       | critical: member, each admin |
| key revoked or invalid, or lost trade     | suspended, reason "invalid" or "no_trade"      | stopped           | critical: member, each admin |
| exchange timeout, 5xx or rate limit       | unchanged, check_failures + 1                  | keeps running     | warning: member              |

UNAVAILABLE_LIMIT consecutive unavailable checks spanning at least UNAVAILABLE_MIN_SPAN_SECONDS count as "invalid".
An ok check resets the count. A suspended credential is never reactivated here: the member connects a key again.
Only the member who owns the key is touched; no position is closed.

Suspension keeps the sealed key: status "suspended" alone keeps it from ever being opened (every read that opens a
key filters on status "active"), and an operator can still undo a false suspension.

Breaker (common-mode faults: a worker clock behind by about two minutes makes every Coinbase JWT fail; an exchange
auth outage answers 401 to everyone): within BREAKER_WINDOW_SECONDS on one exchange, once auth-type suspensions
("invalid" or "no_trade" found by a check or an order) reach BREAKER_MIN_MEMBERS distinct members, and members
with an auth-type finding (suspended or held) are at least BREAKER_MIN_SHARE of the members checked there, every
further auth-type finding on that exchange is recorded as "unavailable" with held_finding set (check_failures + 1,
no suspension) and every admin gets one critical alert per hour. "can_withdraw" is never held. The window is counted from credential_checks.

Key material: a credential is opened only by re-reading it with its id, its owner and status "active". The plaintext
lives in a local dict for one check and is cleared after it. Nothing written to Mongo, alerts or logs holds the key,
the secret or exchange error text; errors are recorded by class name only.
"""

import logging
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from pymongo import ReturnDocument

from services.alert_service import AlertService
from services.credential_loader_v2 import NoActiveCredential
from services.credential_vault_v2 import CredentialOpener, CredentialVaultError
from services.exchange_key_permissions_v2 import KeyCheckError, KeyCheckUnavailable, KeyPermissions
from services.structured_logging import log_event

logger = logging.getLogger(__name__)

RECHECK_INTERVAL_SECONDS = 12 * 3600
UNAVAILABLE_LIMIT = 3
UNAVAILABLE_MIN_SPAN_SECONDS = 3600
# The worker runs check_due every DUE_SWEEP_SECONDS; one sweep checks at most DUE_BATCH keys, oldest first.
DUE_SWEEP_SECONDS = 600
DUE_BATCH = 500

OK = "ok"
CAN_WITHDRAW = "can_withdraw"
INVALID = "invalid"
NO_TRADE = "no_trade"
UNAVAILABLE = "unavailable"
SUSPENDED = "suspended"

MEMBER_SUSPENDED_ALERT = "exchange_key_suspended"
ADMIN_SUSPENDED_ALERT = "member_exchange_key_suspended"
MEMBER_UNAVAILABLE_ALERT = "exchange_key_check_unavailable"
BOT_HALT_REASON = "exchange_key_suspended"
# One open warning per member is refreshed instead of a new one per failed check.
UNAVAILABLE_ALERT_DEDUPE_SECONDS = 3600

# The auth-finding breaker (see the module docstring).
BREAKER_WINDOW_SECONDS = 600
BREAKER_MIN_MEMBERS = 3
BREAKER_MIN_SHARE = 0.5
BREAKER_ALERT_DEDUPE_SECONDS = 3600
ADMIN_BREAKER_ALERT = "exchange_key_suspension_breaker"
# Findings the breaker may hold, and the check sources that count as one (not "unavailable_limit").
AUTH_FINDINGS = (INVALID, NO_TRADE)
AUTH_FINDING_SOURCES = ("scheduled", "order")

# Metadata only: never the sealed key.
METADATA_PROJECTION = {"_id": 0, "sealed": 0}

_MEMBER_REASON_TEXT = {
    CAN_WITHDRAW: "can now withdraw or move funds",
    INVALID: "was refused by the exchange or could not be checked for over an hour",
    NO_TRADE: "can no longer trade",
}


@dataclass(frozen=True)
class HealthResult:
    outcome: str  # ok, can_withdraw, invalid, no_trade or unavailable
    credential_id: str
    check_failures: int = 0
    suspended: bool = False


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


class CredentialHealthV2:
    def __init__(self, db: Any, opener: CredentialOpener | None, checkers: dict[str, Any], alerts: AlertService | None):
        if opener is None:
            raise ValueError("Credential health checks need the worker's opener; this process holds no credential private key")
        self.db = db
        self._opener = opener
        self.checkers = checkers
        self.alerts = alerts or AlertService(db)

    async def due(self, now: datetime) -> list[dict[str, Any]]:
        """Active credentials not checked within RECHECK_INTERVAL_SECONDS, as metadata without the sealed key.

        Never-checked first, then oldest checked_at first, so a batch cap never starves a key.
        """
        cutoff = _iso(now - timedelta(seconds=RECHECK_INTERVAL_SECONDS))
        query = {"status": "active", "$or": [{"checked_at": {"$lt": cutoff}}, {"checked_at": {"$exists": False}}]}
        records = await self.db.exchange_credentials.find(query, METADATA_PROJECTION).sort("checked_at", 1).to_list(DUE_BATCH)
        for record in records:
            record.pop("sealed", None)
        return records

    async def check_due(self, now: datetime) -> list[tuple[str, str]]:
        """Check every due credential, oldest first. One failure is recorded by class name and never stops the rest.

        Returns (credential id, outcome or exception class name) per credential, in the order checked.
        """
        results: list[tuple[str, str]] = []
        for credential in await self.due(now):
            try:
                result = await self.check(credential, now)
                results.append((credential["id"], result.outcome))
            except Exception as exc:  # class name only: the text may echo key material
                results.append((credential["id"], exc.__class__.__name__))
                log_event(
                    logger,
                    logging.ERROR,
                    "exchange_key_check_failed",
                    user_id=credential.get("user_id"),
                    exchange=credential.get("exchange"),
                    error=exc.__class__.__name__,
                )
        return results

    async def check(self, credential: dict[str, Any], now: datetime) -> HealthResult:
        """Re-check one stored key and apply the policy. Raises NoActiveCredential if it is no longer active."""
        user_id, exchange = credential["user_id"], credential["exchange"]
        record = await self.db.exchange_credentials.find_one(
            {"id": credential["id"], "user_id": user_id, "exchange": exchange, "status": "active"}
        )
        if not record:
            raise NoActiveCredential("No active key to check")
        checker = self.checkers.get(exchange)
        if checker is None:
            raise ValueError("No permission checker for this exchange")

        permissions, error, key_fault = await self._run_checker(checker, record)
        if permissions is None:
            outcome = INVALID if key_fault else UNAVAILABLE
        elif permissions.can_withdraw:
            outcome = CAN_WITHDRAW
        elif not permissions.can_trade:
            outcome = NO_TRADE
        else:
            outcome = OK

        if outcome == OK:
            return await self._record_ok(record, permissions, now)
        if outcome == UNAVAILABLE:
            return await self._record_unavailable(record, now, error)
        if outcome in AUTH_FINDINGS:
            held = await self._hold_if_breaker_open(record, outcome, now, error=error, source="scheduled")
            if held is not None:
                return held
        return await self._suspend(record, outcome, now, error=error, source="scheduled", failures=record.get("check_failures", 0))

    async def on_order_auth_error(self, user_id: str, exchange: str, now: datetime) -> None:
        """The exchange refused the key during an order: the "invalid" row. The member's bot stops even with no key left to suspend."""
        record = await self.db.exchange_credentials.find_one(
            {"user_id": user_id, "exchange": exchange, "status": "active"}, METADATA_PROJECTION
        )
        if record:
            held = await self._hold_if_breaker_open(record, INVALID, now, error="AdapterAuthError", source="order")
            if held is None:
                await self._suspend(record, INVALID, now, error="AdapterAuthError", source="order", failures=record.get("check_failures", 0))
        else:
            await self._stop_bots(user_id, exchange, now)
            log_event(logger, logging.WARNING, "exchange_key_order_auth_error_no_active_key", user_id=user_id, exchange=exchange)

    async def _run_checker(self, checker: Any, record: dict[str, Any]) -> tuple[KeyPermissions | None, str | None, bool]:
        """Open the key, ask the exchange, drop the plaintext.

        Returns (permissions, None, False) on an answer, else (None, the error's class name, whether it is the key's fault).
        """
        secret = self._opener.open(record.get("sealed"))  # CredentialVaultError propagates: a worker fault, not a key finding
        try:
            api_key, api_secret = secret.get("api_key"), secret.get("api_secret")
            if not isinstance(api_key, str) or not isinstance(api_secret, str):
                raise CredentialVaultError("Credential record is incomplete")
            try:
                return await checker.check(api_key, api_secret), None, False
            except KeyCheckUnavailable as exc:
                return None, exc.__class__.__name__, False
            except KeyCheckError as exc:
                # KeyRejected, or a bare KeyCheckError that does not say whose fault it is: fail closed as the key's.
                return None, exc.__class__.__name__, True
            except Exception as exc:  # anything else: counted as unavailable, recorded by class name only, never its text
                return None, exc.__class__.__name__, False
        finally:
            secret.clear()
            del secret

    async def _record_ok(self, record: dict[str, Any], permissions: KeyPermissions, now: datetime) -> HealthResult:
        await self.db.exchange_credentials.update_one(
            {"id": record["id"], "user_id": record["user_id"], "status": "active"},
            {"$set": {"checked_at": _iso(now), "check_failures": 0, "permissions": asdict(permissions)}, "$unset": {"first_failure_at": ""}},
        )
        await self._write_check(record, OK, 0, now, error=None, source="scheduled")
        log_event(logger, logging.INFO, "exchange_key_check_ok", user_id=record["user_id"], exchange=record["exchange"])
        return HealthResult(OK, record["id"], 0)

    async def _breaker_count(self, exchange: str, now: datetime) -> int | None:
        """The number of members with an auth-type suspension on this exchange in the window, if the breaker is open.

        Open when auth-type suspensions come from BREAKER_MIN_MEMBERS distinct members, and members with an auth-type
        finding (suspended, or held by this breaker: held_finding) are at least BREAKER_MIN_SHARE of the distinct
        members checked on this exchange in the window. A held finding keeps its auth-type identity here, so holding
        keys never dilutes the share; an ordinary unavailable check (timeout, 5xx) does.
        """
        cutoff = _iso(now - timedelta(seconds=BREAKER_WINDOW_SECONDS))
        checks = await self.db.credential_checks.find(
            {"exchange": exchange, "checked_at": {"$gte": cutoff}},
            {"_id": 0, "user_id": 1, "outcome": 1, "source": 1, "held_finding": 1},
        ).to_list(None)
        checked = {check["user_id"] for check in checks}
        suspended = {check["user_id"] for check in checks if check.get("outcome") in AUTH_FINDINGS and check.get("source") in AUTH_FINDING_SOURCES}
        held = {check["user_id"] for check in checks if check.get("held_finding") in AUTH_FINDINGS}
        refused = suspended | held
        if len(suspended) >= BREAKER_MIN_MEMBERS and checked and len(refused) >= BREAKER_MIN_SHARE * len(checked):
            return len(suspended)
        return None

    async def _hold_if_breaker_open(self, record: dict[str, Any], finding: str, now: datetime, *, error: str | None, source: str) -> HealthResult | None:
        """With the breaker open, record an auth-type finding as unavailable instead of suspending. None when closed."""
        exchange = record["exchange"]
        count = await self._breaker_count(exchange, now)
        if count is None:
            return None
        log_event(logger, logging.WARNING, "exchange_key_suspension_held", user_id=record["user_id"], exchange=exchange, finding=finding, source=source, error=error)
        result = await self._record_unavailable(record, now, error, source=source, held_finding=finding)
        await self._alert_breaker(exchange, count)
        return result

    async def _alert_breaker(self, exchange: str, count: int) -> None:
        minutes = BREAKER_WINDOW_SECONDS // 60
        for admin_id in await self._admin_ids():
            await self.alerts.emit(
                admin_id,
                ADMIN_BREAKER_ALERT,
                "critical",
                f"{count} members' {exchange} keys were refused within {minutes} minutes, so further {exchange} key refusals "
                "are held as unavailable instead of suspended. Check that the worker clock is NTP-synced and whether "
                f"{exchange} has an outage.",
                context={"exchange": exchange, "suspended_members": count, "window_seconds": BREAKER_WINDOW_SECONDS},
                dedupe_seconds=BREAKER_ALERT_DEDUPE_SECONDS,
                dedupe_field="exchange",
            )

    async def _record_unavailable(
        self, record: dict[str, Any], now: datetime, error: str | None, *, source: str = "scheduled", held_finding: str | None = None
    ) -> HealthResult:
        credentials = self.db.exchange_credentials
        owner_active = {"id": record["id"], "user_id": record["user_id"], "status": "active"}
        # checked_at stays put, so the credential stays due and the next sweep tries again.
        updated = await credentials.find_one_and_update(
            owner_active, {"$inc": {"check_failures": 1}, "$set": {"last_failure_at": _iso(now)}}, return_document=ReturnDocument.AFTER
        )
        if not updated:
            raise NoActiveCredential("No active key to check")
        failures = updated.get("check_failures", 1)
        first = updated.get("first_failure_at")
        if not first:
            await credentials.update_one({**owner_active, "first_failure_at": {"$exists": False}}, {"$set": {"first_failure_at": _iso(now)}})
            first = _iso(now)
        span = (now - datetime.fromisoformat(first)).total_seconds()
        if failures >= UNAVAILABLE_LIMIT and span >= UNAVAILABLE_MIN_SPAN_SECONDS:
            return await self._suspend(updated, INVALID, now, error=error, source="unavailable_limit", failures=failures)

        await self._write_check(record, UNAVAILABLE, failures, now, error=error, source=source, held_finding=held_finding)
        exchange = record["exchange"]
        await self.alerts.emit(
            record["user_id"],
            MEMBER_UNAVAILABLE_ALERT,
            "warning",
            f"We could not reach {exchange} to check your key. Your bot keeps running. If this lasts over an hour, the key will be suspended.",
            context={"exchange": exchange, "credential_id": record["id"], "check_failures": failures},
            dedupe_seconds=UNAVAILABLE_ALERT_DEDUPE_SECONDS,
        )
        log_event(logger, logging.WARNING, "exchange_key_check_unavailable", user_id=record["user_id"], exchange=exchange, failures=failures, error=error)
        return HealthResult(UNAVAILABLE, record["id"], failures)

    async def _suspend(self, record: dict[str, Any], reason: str, now: datetime, *, error: str | None, source: str, failures: int) -> HealthResult:
        user_id, exchange = record["user_id"], record["exchange"]
        # The sealed key stays (batch B gate I2a): status "suspended" alone keeps it from ever being opened again,
        # and an operator can still undo a false suspension. Deleting the record (M2) drops it.
        result = await self.db.exchange_credentials.update_one(
            {"id": record["id"], "user_id": user_id, "status": "active"},
            {"$set": {"status": SUSPENDED, "suspended_reason": reason, "suspended_at": _iso(now), "checked_at": _iso(now)}},
        )
        await self._stop_bots(user_id, exchange, now)
        await self._write_check(record, reason, failures, now, error=error, source=source)
        if result.matched_count == 1:
            await self._alert_suspended(record, reason)
        log_event(logger, logging.WARNING, "exchange_key_suspended", user_id=user_id, exchange=exchange, reason=reason, source=source, error=error)
        return HealthResult(reason, record["id"], failures, suspended=True)

    async def _stop_bots(self, user_id: str, exchange: str, now: datetime) -> None:
        """Stop this member's bots on this exchange, or all of the member's bots where a bot names no exchange. Positions stay open."""
        await self.db.bot_configs.update_many(
            {"user_id": user_id, "$or": [{"exchange": exchange}, {"exchange": {"$exists": False}}]},
            {"$set": {"is_active": False, "halt_reason": BOT_HALT_REASON, "updated_at": _iso(now)}},
        )

    async def _admin_ids(self) -> list[str]:
        admins = await self.db.users.find({"roles": "admin", "status": {"$ne": "suspended"}}, {"_id": 0, "id": 1}).to_list(None)
        return [admin["id"] for admin in admins]

    async def _alert_suspended(self, record: dict[str, Any], reason: str) -> None:
        exchange = record["exchange"]
        context = {"exchange": exchange, "credential_id": record["id"], "key_last4": record.get("key_last4"), "reason": reason}
        await self.alerts.emit(
            record["user_id"],
            MEMBER_SUSPENDED_ALERT,
            "critical",
            f"Your {exchange} key {_MEMBER_REASON_TEXT[reason]}, so it is suspended and your bot on {exchange} is stopped. "
            "Open positions were left as they are. Connect a new key to resume.",
            context=context,
        )
        for admin_id in await self._admin_ids():
            if admin_id == record["user_id"]:
                continue
            await self.alerts.emit(
                admin_id,
                ADMIN_SUSPENDED_ALERT,
                "critical",
                f"A member's {exchange} key was suspended ({reason}) and their bot on {exchange} was stopped.",
                context={**context, "member_id": record["user_id"]},
            )

    async def _write_check(
        self, record: dict[str, Any], outcome: str, failures: int, now: datetime, *, error: str | None, source: str, held_finding: str | None = None
    ) -> None:
        check = {
            "id": str(uuid.uuid4()),
            "credential_id": record["id"],
            "user_id": record["user_id"],
            "exchange": record["exchange"],
            "outcome": outcome,
            "check_failures": failures,
            "error": error,
            "source": source,
            "checked_at": _iso(now),
        }
        if held_finding:
            check["held_finding"] = held_finding  # the breaker recorded this auth-type finding as unavailable
        await self.db.credential_checks.insert_one(check)
