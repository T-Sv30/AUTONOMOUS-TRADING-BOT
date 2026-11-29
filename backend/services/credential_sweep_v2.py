"""Alert when a key connection stopped halfway and left a member with no active key.

Connecting a key inserts the new record as "pending", marks the old one "replaced", then activates the new
one. A crash or a lost database connection between the last two steps leaves a pending record and no
active key, and the error path that would undo it never runs. The member's own recovery is to connect the
key again; this sweep makes sure they and every admin are told. It changes nothing but an alert marker on
the pending record, which also stops the same record from alerting twice.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from services.alert_service import AlertService
from services.structured_logging import log_event

logger = logging.getLogger(__name__)

# A connect finishes in milliseconds once the record is pending; anything older has stopped.
STALE_PENDING_SECONDS = 120
SWEEP_INTERVAL_SECONDS = 300
MEMBER_ALERT = "exchange_key_missing"
ADMIN_ALERT = "member_exchange_key_missing"


class CredentialSweepV2:
    def __init__(self, db, alerts: AlertService | None = None):
        self.db = db
        self.alerts = alerts or AlertService(db)

    async def admin_ids(self) -> list[str]:
        admins = await self.db.users.find({"roles": "admin", "status": {"$ne": "suspended"}}, {"_id": 0, "id": 1}).to_list(None)
        return [admin["id"] for admin in admins]

    async def sweep(self, now: datetime | None = None) -> int:
        """Alert for each stopped connection. Returns how many records raised an alert."""
        now = now or datetime.now(UTC)
        cutoff = (now - timedelta(seconds=STALE_PENDING_SECONDS)).isoformat()
        credentials = self.db.exchange_credentials
        stalled = await credentials.find(
            {"status": "pending", "created_at": {"$lte": cutoff}, "missing_key_alerted_at": {"$exists": False}},
            {"_id": 0, "sealed": 0},
        ).to_list(500)
        admins: list[str] | None = None
        raised = 0
        for record in stalled:
            active = await credentials.find_one({"user_id": record["user_id"], "exchange": record["exchange"], "status": "active"}, {"_id": 0, "id": 1})
            if active:
                continue
            # Claim the record first, so two workers never send the same alert.
            claimed = await credentials.find_one_and_update(
                {"id": record["id"], "status": "pending", "missing_key_alerted_at": {"$exists": False}},
                {"$set": {"missing_key_alerted_at": now.isoformat()}},
            )
            if not claimed:
                continue
            if admins is None:
                admins = await self.admin_ids()
            await self.notify(record, admins)
            raised += 1
        return raised

    async def notify(self, record: dict[str, Any], admins: list[str]) -> None:
        exchange = record["exchange"]
        context = {"exchange": exchange, "credential_id": record["id"], "key_last4": record.get("key_last4")}
        await self.alerts.emit(
            record["user_id"],
            MEMBER_ALERT,
            "critical",
            f"Connecting your {exchange} key did not finish, so no {exchange} key is active. Connect the key again.",
            context=context,
        )
        for admin_id in admins:
            await self.alerts.emit(
                admin_id,
                ADMIN_ALERT,
                "critical",
                f"A member's {exchange} key connection stopped halfway and left no active key. The member has been asked to connect it again.",
                context={**context, "member_id": record["user_id"]},
            )
        log_event(logger, logging.WARNING, "exchange_key_missing_alerted", user_id=record["user_id"], exchange=exchange, admins=len(admins))

    async def run_forever(self, stop_requested) -> None:
        """Sweep every SWEEP_INTERVAL_SECONDS until stop_requested() is true. A failed sweep is logged, never raised."""
        while not stop_requested():
            try:
                await self.sweep()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_event(logger, logging.ERROR, "credential_sweep_failed", error=exc.__class__.__name__)
            await asyncio.sleep(SWEEP_INTERVAL_SECONDS)
