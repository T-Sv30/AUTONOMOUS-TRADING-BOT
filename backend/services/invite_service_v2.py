import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from pymongo import ReturnDocument

# Bump this when docs/MEMBER_TERMS.md changes; each member's record shows the version they accepted.
TERMS_VERSION = "2026-11-28"

PUBLIC_PROJECTION = {"_id": 0, "code_hash": 0}


def hash_code(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


class InviteServiceV2:
    """Single-use, expiring signup invites. Only a hash of the code is stored."""

    def __init__(self, db):
        self.db = db

    async def create(self, created_by: str, expires_in_days: int = 7, email: str | None = None) -> tuple[str, dict[str, Any]]:
        """Return the plaintext code (shown once, never stored) and the stored document."""
        code = secrets.token_urlsafe(24)
        now = datetime.now(UTC)
        expires_at = now + timedelta(days=expires_in_days)
        invite = {
            "id": str(uuid.uuid4()),
            "code_hash": hash_code(code),
            "email": email.lower().strip() if email else None,
            "created_by": created_by,
            "created_at": now,
            "expires_at": expires_at,
            "expires_at_ts": expires_at,  # the TTL index sits on this BSON date
            "used_at": None,
            "used_by": None,
            "revoked": False,
        }
        await self.db.invites.insert_one(dict(invite))
        return code, invite

    async def claim(self, code: str, email: str, used_by: str | None = None) -> dict[str, Any] | None:
        """Atomically mark a usable invite as used. One find_one_and_update, so two signups cannot share a code."""
        now = datetime.now(UTC)
        email = email.lower().strip()
        return await self.db.invites.find_one_and_update(
            {
                "code_hash": hash_code(code),
                "used_at": None,
                "revoked": False,
                "expires_at": {"$gt": now},
                "$or": [{"email": None}, {"email": email}],
            },
            {"$set": {"used_at": now, "used_by": used_by}},
            return_document=ReturnDocument.AFTER,
            projection={"_id": 0},
        )

    async def release(self, invite_id: str) -> None:
        """Give a claimed invite back when the user could not be created."""
        await self.db.invites.update_one({"id": invite_id}, {"$set": {"used_at": None, "used_by": None}})

    async def revoke(self, invite_id: str) -> bool:
        result = await self.db.invites.update_one({"id": invite_id}, {"$set": {"revoked": True}})
        return result.matched_count > 0

    async def list(self, limit: int = 100) -> list[dict[str, Any]]:
        return await self.db.invites.find({}, PUBLIC_PROJECTION).sort("created_at", -1).limit(limit).to_list(limit)
