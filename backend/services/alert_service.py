from datetime import UTC, datetime, timedelta
from typing import Any

from pymongo import ReturnDocument


class AlertService:
    def __init__(self, db):
        self.db = db

    @staticmethod
    def utc_now() -> str:
        return datetime.now(UTC).isoformat()

    async def emit(
        self,
        user_id: str,
        alert_type: str,
        severity: str,
        message: str,
        context: dict[str, Any] | None = None,
        dedupe_seconds: int = 0,
        dedupe_field: str = "symbol",
    ) -> dict[str, Any]:
        """Insert an alert. With dedupe_seconds > 0, a matching open alert seen within that window is counted instead.

        A match has the same user, type and context[dedupe_field] (the symbol by default), is not acknowledged, and was
        last seen inside the window.
        """
        context = context or {}
        now = self.utc_now()
        if dedupe_seconds > 0:
            cutoff = (datetime.fromisoformat(now) - timedelta(seconds=dedupe_seconds)).isoformat()
            repeated = await self.db.alerts.find_one_and_update(
                {
                    "user_id": user_id,
                    "type": alert_type,
                    f"context.{dedupe_field}": context.get(dedupe_field),
                    "acknowledged": False,
                    "last_seen_at": {"$gte": cutoff},
                },
                {"$inc": {"count": 1}, "$set": {"last_seen_at": now, "severity": severity, "message": message, "context": context}},
                sort=[("last_seen_at", -1)],
                return_document=ReturnDocument.AFTER,
                projection={"_id": 0},
            )
            if repeated:
                repeated.pop("_id", None)
                return repeated
        alert = {
            "user_id": user_id,
            "type": alert_type,
            "severity": severity,
            "message": message,
            "context": context,
            "created_at": now,
            "last_seen_at": now,
            "count": 1,
            "acknowledged": False,
        }
        await self.db.alerts.insert_one(dict(alert))  # copy: insert_one adds an ObjectId _id that breaks JSON responses
        return alert

    async def admin_ids(self) -> list[str]:
        """Every admin who is not suspended."""
        admins = await self.db.users.find({"roles": "admin", "status": {"$ne": "suspended"}}, {"_id": 0, "id": 1}).to_list(None)
        return [admin["id"] for admin in admins if admin.get("id")]

    async def emit_to_member_and_admins(
        self,
        user_id: str | None,
        alert_type: str,
        severity: str,
        message: str,
        context: dict[str, Any] | None = None,
        dedupe_seconds: int = 0,
        dedupe_field: str = "symbol",
    ) -> list[str]:
        """One alert to the member (when given) and one to every admin, each deduplicated as emit does.

        Returns the recipients. A member who is also an admin gets one alert.
        """
        recipients = [user_id] if user_id else []
        recipients += [admin_id for admin_id in await self.admin_ids() if admin_id not in recipients]
        for recipient in recipients:
            await self.emit(recipient, alert_type, severity, message, context, dedupe_seconds=dedupe_seconds, dedupe_field=dedupe_field)
        return recipients

    async def list_alerts(self, user_id: str, limit: int = 100):
        return await self.db.alerts.find({"user_id": user_id}, {"_id": 0}).sort("created_at", -1).limit(limit).to_list(limit)
