import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException

from services.authorization_v2 import Role, is_admin, normalize_roles, public_user
from services.live_pre_submit_safety_service_v2 import LivePreSubmitSafetyServiceV2
from services.refresh_token_service_v2 import RefreshTokenServiceV2

ASSIGNABLE_ROLES = {Role.MEMBER.value, Role.TRADER.value, Role.ADMIN.value}
SUSPENDED = "suspended"


class MemberAdminServiceV2:
    """Admin actions on members: suspend, reinstate, grant roles. Every action is written to admin_audit."""

    def __init__(self, db):
        self.db = db

    @staticmethod
    def now() -> str:
        return datetime.now(UTC).isoformat()

    async def audit(self, admin: dict[str, Any], action: str, target_user_id: str | None, details: dict[str, Any] | None = None) -> None:
        await self.db.admin_audit.insert_one(
            {"id": str(uuid.uuid4()), "admin_id": admin["id"], "action": action, "target_user_id": target_user_id, "details": details or {}, "at": self.now()}
        )

    async def load(self, user_id: str) -> dict[str, Any]:
        user = await self.db.users.find_one({"id": user_id}, {"_id": 0, "password_hash": 0})
        if not user:
            raise HTTPException(status_code=404, detail="Member not found")
        return user

    @staticmethod
    def is_active_admin(user: dict[str, Any]) -> bool:
        return is_admin(user) and user.get("status") != SUSPENDED

    async def other_active_admins(self, user_id: str) -> int:
        return await self.db.users.count_documents({"roles": Role.ADMIN.value, "status": {"$ne": SUSPENDED}, "id": {"$ne": user_id}})

    @staticmethod
    def member_view(user: dict[str, Any]) -> dict[str, Any]:
        return {**public_user(user), "status": user.get("status", "active"), "created_at": user.get("created_at"), "invited_by": user.get("invited_by")}

    async def suspend(self, admin: dict[str, Any], user_id: str, reason: str) -> dict[str, Any]:
        if user_id == admin["id"]:
            raise HTTPException(status_code=400, detail="You cannot suspend yourself")
        user = await self.load(user_id)
        if self.is_active_admin(user) and await self.other_active_admins(user_id) == 0:
            raise HTTPException(status_code=400, detail="Cannot suspend the last active admin")
        now = self.now()
        # token_version bump revokes every access token already issued; the 403 check runs before the version check.
        await self.db.users.update_one({"id": user_id}, {"$set": {"status": SUSPENDED, "suspended_at": now}, "$inc": {"token_version": 1}})
        await RefreshTokenServiceV2(self.db).revoke_user(user_id)
        await self.db.bot_configs.update_many({"user_id": user_id}, {"$set": {"is_active": False, "halt_reason": "account_suspended", "updated_at": now}})
        await LivePreSubmitSafetyServiceV2(self.db).create_halt(user_id=user_id, scope="user", reason="account_suspended", created_by=admin["id"])
        await self.audit(admin, "suspend", user_id, {"reason": reason})
        return self.member_view(await self.load(user_id))

    async def reinstate(self, admin: dict[str, Any], user_id: str) -> dict[str, Any]:
        await self.load(user_id)
        # The user halt stays: an admin releases it with the existing halt release route.
        await self.db.users.update_one({"id": user_id}, {"$set": {"status": "active"}, "$unset": {"suspended_at": ""}})
        await self.audit(admin, "reinstate", user_id)
        return self.member_view(await self.load(user_id))

    async def set_roles(self, admin: dict[str, Any], user_id: str, add: set[str], remove: set[str]) -> dict[str, Any]:
        unknown = (add | remove) - ASSIGNABLE_ROLES
        if unknown:
            raise HTTPException(status_code=400, detail=f"Unknown role: {', '.join(sorted(unknown))}")
        user = await self.load(user_id)
        before = normalize_roles(user)
        after = (before | add) - remove or {Role.MEMBER.value}
        if Role.ADMIN.value not in after and self.is_active_admin(user) and await self.other_active_admins(user_id) == 0:
            raise HTTPException(status_code=400, detail="Cannot remove the last active admin")
        await self.db.users.update_one({"id": user_id}, {"$set": {"roles": sorted(after)}})
        await self.audit(admin, "set_roles", user_id, {"before": sorted(before), "after": sorted(after)})
        return self.member_view(await self.load(user_id))

    async def list_members(self, limit: int) -> list[dict[str, Any]]:
        users = await self.db.users.find({}, {"_id": 0, "password_hash": 0}).sort("created_at", -1).limit(limit).to_list(limit)
        return [self.member_view(user) for user in users]

    async def list_audit(self, limit: int) -> list[dict[str, Any]]:
        return await self.db.admin_audit.find({}, {"_id": 0}).sort("at", -1).limit(limit).to_list(limit)
