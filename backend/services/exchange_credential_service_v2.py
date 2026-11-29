import logging
import uuid
from dataclasses import asdict
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError

from services.credential_vault_v2 import CredentialSealer
from services.exchange_key_permissions_v2 import CoinbaseAdvancedKeyChecker, KeyCheckError, KrakenKeyChecker
from services.structured_logging import log_event

logger = logging.getLogger(__name__)

SUPPORTED_EXCHANGES = {"coinbase_advanced": CoinbaseAdvancedKeyChecker, "kraken": KrakenKeyChecker}

CHECK_FAILED_MESSAGE = "The exchange could not confirm this key's permissions"
WITHDRAW_MESSAGE = "Keys that can withdraw or move funds are not accepted. Create a key without transfer or withdrawal rights."


def public_credential(record: dict[str, Any]) -> dict[str, Any]:
    """The only shape that leaves the server. It never includes the sealed form."""
    permissions = {key: value for key, value in (record.get("permissions") or {}).items() if key not in {"raw", "ip_allowlist"}}
    return {
        "id": record["id"],
        "exchange": record["exchange"],
        "label": record.get("label"),
        "key_last4": record["key_last4"],
        "permissions": permissions,
        "ip_allowlist": (record.get("permissions") or {}).get("ip_allowlist"),
        "status": record["status"],
        "checked_at": record.get("checked_at"),
        "created_at": record.get("created_at"),
    }


class ExchangeCredentialServiceV2:
    def __init__(self, db, sealer: CredentialSealer | None, checkers: dict[str, object]):
        self.db = db
        self.sealer = sealer
        self.checkers = checkers

    async def connect(self, user_id: str, exchange: str, api_key: str, api_secret: str, label: str | None) -> dict[str, Any]:
        checker = self.checkers.get(exchange)
        if checker is None:
            raise HTTPException(status_code=400, detail="Unsupported exchange")
        if self.sealer is None:
            raise HTTPException(status_code=503, detail="Key storage is not configured")
        try:
            permissions = await checker.check(api_key, api_secret)
        except KeyCheckError:
            log_event(logger, logging.INFO, "credential_rejected", user_id=user_id, exchange=exchange, reason="check_failed")
            raise HTTPException(status_code=400, detail=CHECK_FAILED_MESSAGE) from None
        if permissions.can_withdraw:
            log_event(logger, logging.INFO, "credential_rejected", user_id=user_id, exchange=exchange, reason="can_withdraw")
            raise HTTPException(status_code=400, detail=WITHDRAW_MESSAGE)
        sealed = self.sealer.seal({"api_key": api_key, "api_secret": api_secret})
        now = datetime.now(UTC)
        record = {
            "id": str(uuid.uuid4()),
            "user_id": user_id,
            "exchange": exchange,
            "label": label,
            "key_last4": api_key[-4:],
            "sealed": sealed,
            "permissions": asdict(permissions),
            "status": "pending",
            "checked_at": now.isoformat(),
            "created_at": now.isoformat(),
        }
        # The new record goes in as "pending" (outside the partial unique index). The old record keeps its
        # sealed key until the new one is active, so no failure here can leave the member without a key.
        credentials = self.db.exchange_credentials
        await credentials.insert_one(dict(record))
        replaced_filter = {"replaced_by": record["id"], "status": "replaced"}
        try:
            await credentials.update_many(
                {"user_id": user_id, "exchange": exchange, "status": "active"},
                {"$set": {"status": "replaced", "replaced_at": now.isoformat(), "replaced_by": record["id"]}},
            )
            await credentials.update_one({"id": record["id"], "user_id": user_id, "status": "pending"}, {"$set": {"status": "active"}})
        except DuplicateKeyError:
            # A concurrent connect holds the active slot, so the old key cannot be reactivated: it stays replaced.
            await self._drop_sealed_of_replaced(credentials, record["id"])
            await credentials.delete_one({"id": record["id"], "status": "pending"})
            raise HTTPException(status_code=409, detail="Another key connection for this exchange is in progress") from None
        except Exception:
            try:
                await credentials.update_many(replaced_filter, {"$set": {"status": "active"}, "$unset": {"replaced_by": ""}})
            finally:
                await credentials.delete_one({"id": record["id"], "status": "pending"})
            raise
        await self._drop_sealed_of_replaced(credentials, record["id"])
        record["status"] = "active"
        log_event(logger, logging.INFO, "credential_connected", user_id=user_id, exchange=exchange)
        return public_credential(record)

    async def _drop_sealed_of_replaced(self, credentials, new_id: str) -> None:
        """Best effort: a failure leaves a sealed blob on a replaced record, which is harmless and must not fail the request."""
        try:
            await credentials.update_many({"replaced_by": new_id}, {"$unset": {"sealed": ""}})
        except Exception:
            log_event(logger, logging.WARNING, "credential_replaced_cleanup_failed")

    async def list(self, user_id: str) -> list[dict[str, Any]]:
        cursor = self.db.exchange_credentials.find({"user_id": user_id, "status": {"$nin": ["deleted", "pending"]}}, {"_id": 0, "sealed": 0}).sort("created_at", -1)
        return [public_credential(record) async for record in cursor]

    async def delete(self, user_id: str, credential_id: str) -> bool:
        result = await self.db.exchange_credentials.update_one(
            {"id": credential_id, "user_id": user_id, "status": {"$ne": "deleted"}},
            {"$set": {"status": "deleted", "deleted_at": datetime.now(UTC).isoformat()}, "$unset": {"sealed": ""}},
        )
        return result.matched_count == 1
