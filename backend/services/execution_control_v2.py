from datetime import UTC, datetime, timedelta
from typing import Any

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError


class ExecutionControlV2:
    def __init__(self, db, lock_ttl_seconds: int = 30):
        self.db = db
        self.lock_ttl_seconds = lock_ttl_seconds

    @staticmethod
    def utc_now() -> datetime:
        return datetime.now(UTC)

    @staticmethod
    def utc_now_iso() -> str:
        return datetime.now(UTC).isoformat()

    @staticmethod
    def build_idempotency_key(user_id: str, symbol: str, side: str, signal_snapshot: dict[str, Any] | None = None) -> str:
        """One key per decision: the same strategy may trade again on a later closed candle."""
        signal_snapshot = signal_snapshot or {}
        strategy = signal_snapshot.get("selected", {}).get("strategy") or signal_snapshot.get("strategy", "unknown")
        timeframe = signal_snapshot.get("timeframe")
        if not timeframe:
            raise ValueError("signal_snapshot.timeframe is required")
        decision_candle_close = signal_snapshot.get("decision_candle_close")
        if not decision_candle_close:
            raise ValueError("signal_snapshot.decision_candle_close is required")
        return f"{user_id}:{symbol}:{side}:{strategy}:{timeframe}:{decision_candle_close}"

    async def acquire_lock(self, user_id: str, symbol: str, side: str) -> dict[str, Any]:
        return await self.acquire_key_lock(f"{user_id}:{symbol}:{side}", fields={"user_id": user_id, "symbol": symbol, "side": side})

    async def acquire_key_lock(self, key: str, fields: dict[str, Any] | None = None) -> dict[str, Any]:
        """Take the execution lock named key for lock_ttl_seconds. Does not wait.

        The result's token identifies this holder, so release_key_lock never removes a later holder's lock.
        """
        now = self.utc_now()
        now_iso = now.isoformat()
        expires_at = now + timedelta(seconds=self.lock_ttl_seconds)
        expires_at_iso = expires_at.isoformat()

        try:
            acquired = await self.db.execution_locks.find_one_and_update(
                {
                    "key": key,
                    "$or": [
                        {"expires_at": {"$lte": now_iso}},
                        {"expires_at": {"$exists": False}},
                    ],
                },
                {
                    "$set": {
                        **(fields or {}),
                        "key": key,
                        "expires_at": expires_at_iso,
                        "updated_at": now_iso,
                    },
                    "$setOnInsert": {"created_at": now_iso},
                },
                upsert=True,
                return_document=ReturnDocument.AFTER,
                projection={"_id": 0},
            )
        except DuplicateKeyError:
            return {"acquired": False, "key": key, "reason": "execution lock active"}

        if not acquired:
            return {"acquired": False, "key": key, "reason": "execution lock active"}

        if acquired.get("updated_at") != now_iso:
            return {"acquired": False, "key": key, "reason": "execution lock active"}

        return {"acquired": True, "key": key, "expires_at": expires_at_iso, "token": now_iso}

    async def release_key_lock(self, key: str, token: str) -> None:
        """Release a lock taken by acquire_key_lock, only if this holder still owns it."""
        await self.db.execution_locks.delete_one({"key": key, "updated_at": token})

    async def release_lock(self, key: str) -> None:
        await self.db.execution_locks.delete_one({"key": key})

    async def already_executed(self, idempotency_key: str) -> bool:
        # Any attempt that was not rejected may have reached the venue, so it blocks a retry.
        existing = await self.db.trades_v2.find_one({"idempotency_key": idempotency_key, "status": {"$ne": "rejected"}}, {"_id": 0})
        return existing is not None
