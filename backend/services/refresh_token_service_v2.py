"""Rotating refresh tokens.

Only the SHA-256 of a token is stored. Every use of a token retires it and issues the next one in the
same family. A token that is presented again after it was used means two parties hold it, so the
family is revoked and the user's token_version is bumped, which also revokes every access token.
"""

import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from runtime_config import REFRESH_TOKEN_DAYS

# A token presented again this soon after its use is most likely the same browser: a second tab without
# Web Locks, or a response lost on the network. That request gets 401 and nothing else, so it never
# yields a token, and the user's other sessions survive. Later reuse still revokes everything.
REUSE_GRACE_SECONDS = 10


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class RefreshTokenServiceV2:
    def __init__(self, db):
        self.db = db

    async def issue(self, user_id: str, family_id: str | None = None) -> str:
        token = "rt_" + secrets.token_urlsafe(36)
        now = datetime.now(UTC)
        await self.db.refresh_tokens.insert_one(
            {
                "token_hash": hash_token(token),
                "user_id": user_id,
                "family_id": family_id or str(uuid.uuid4()),
                "created_at": now.isoformat(),
                # A BSON date, which the TTL index needs.
                "expires_at_ts": now + timedelta(days=REFRESH_TOKEN_DAYS),
                "used_at": None,
                "revoked": False,
            }
        )
        return token

    async def rotate(self, token: str) -> tuple[str, str] | None:
        token_hash = hash_token(token)
        now = datetime.now(UTC)
        # One atomic claim: of two concurrent uses of the same token, only one wins.
        claimed = await self.db.refresh_tokens.find_one_and_update(
            {"token_hash": token_hash, "used_at": None, "revoked": False, "expires_at_ts": {"$gt": now}},
            {"$set": {"used_at": now.isoformat()}},
        )
        if claimed is None:
            existing = await self.db.refresh_tokens.find_one({"token_hash": token_hash})
            if existing and existing.get("used_at") is not None:
                if self.within_reuse_grace(existing["used_at"], now):
                    return None
                # Two parties hold this token: end every session of the user, not just this family.
                await self.revoke_user(existing["user_id"])
                await self.db.users.update_one({"id": existing["user_id"]}, {"$inc": {"token_version": 1}})
            return None
        user = await self.db.users.find_one({"id": claimed["user_id"]}, {"_id": 0, "status": 1})
        if not user or user.get("status") == "suspended":
            return None
        return claimed["user_id"], await self.issue(claimed["user_id"], claimed["family_id"])

    @staticmethod
    def within_reuse_grace(used_at: str, now: datetime) -> bool:
        try:
            used = datetime.fromisoformat(used_at)
        except (TypeError, ValueError):
            return False
        return timedelta(0) <= now - used <= timedelta(seconds=REUSE_GRACE_SECONDS)

    async def revoke_family(self, family_id: str) -> None:
        await self.db.refresh_tokens.update_many({"family_id": family_id}, {"$set": {"revoked": True}})

    async def revoke_user(self, user_id: str) -> None:
        await self.db.refresh_tokens.update_many({"user_id": user_id}, {"$set": {"revoked": True}})

    async def family_of(self, token: str) -> str | None:
        doc = await self.db.refresh_tokens.find_one({"token_hash": hash_token(token)}, {"family_id": 1})
        return doc["family_id"] if doc else None
