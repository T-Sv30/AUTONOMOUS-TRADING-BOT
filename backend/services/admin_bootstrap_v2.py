from datetime import UTC, datetime
from typing import Any

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from services.authorization_v2 import Role, is_admin

BOOTSTRAP_FLAG_ID = "admin_bootstrap"


class AdminBootstrapV2:
    """Decides who becomes the first admin of a fresh deployment."""

    def __init__(self, db, admin_emails: set[str]):
        self.db = db
        self.admin_emails = {email.lower().strip() for email in admin_emails}

    async def may_sign_up_without_invite(self, email: str) -> bool:
        if self.admin_emails and email.lower().strip() not in self.admin_emails:
            return False
        return await self.db.users.find_one({}, {"_id": 1}) is None

    async def claim_first_admin(self, user_id: str) -> bool:
        """Win the one-time admin claim. The fixed _id makes concurrent callers race on a unique key."""
        try:
            await self.db.system_flags.insert_one({"_id": BOOTSTRAP_FLAG_ID, "user_id": user_id, "at": datetime.now(UTC).isoformat()})
        except DuplicateKeyError:
            return False
        return True

    async def release_first_admin(self) -> None:
        """Undo a won claim when the admin's user document could not be stored, so the next signup can win it."""
        await self.db.system_flags.delete_one({"_id": BOOTSTRAP_FLAG_ID})

    async def apply_env_admin(self, user: dict[str, Any]) -> dict[str, Any]:
        email = str(user.get("email", "")).lower().strip()
        if email not in self.admin_emails or is_admin(user):
            return user
        updated = await self.db.users.find_one_and_update(
            {"id": user["id"]},
            {"$addToSet": {"roles": Role.ADMIN.value}},
            return_document=ReturnDocument.AFTER,
            projection={"_id": 0},
        )
        return updated or user
