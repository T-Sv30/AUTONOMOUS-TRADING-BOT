from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app_state import db
from auth_core import get_current_user
from services.authorization_v2 import is_admin
from services.client_ip_v2 import client_ip, proxy_resolution_ok
from services.invite_service_v2 import InviteServiceV2
from services.member_admin_service_v2 import MemberAdminServiceV2
from services.settings_v2 import SETTINGS

router = APIRouter(prefix="/api/admin")


async def require_admin(current_user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    if not is_admin(current_user):
        raise HTTPException(status_code=403, detail="Admin privileges required")
    return current_user


class InviteCreate(BaseModel):
    model_config = ConfigDict(extra="ignore")
    expires_in_days: int = Field(default=7, ge=1, le=30)
    email: EmailStr | None = None


@router.post("/invites")
async def create_invite(body: InviteCreate, admin: dict[str, Any] = Depends(require_admin)):
    code, invite = await InviteServiceV2(db).create(admin["id"], expires_in_days=body.expires_in_days, email=body.email)
    invite.pop("code_hash", None)
    # The audit row names the invite, never the code or its hash.
    await MemberAdminServiceV2(db).audit(
        admin, "invite_create", None, {"invite_id": invite["id"], "email": invite["email"], "expires_at": invite["expires_at"].isoformat()}
    )
    return {"code": code, "invite": invite}


@router.get("/invites")
async def list_invites(limit: int = Query(100, ge=1, le=500), admin: dict[str, Any] = Depends(require_admin)):
    return {"invites": await InviteServiceV2(db).list(limit)}


@router.post("/invites/{invite_id}/revoke")
async def revoke_invite(invite_id: str, admin: dict[str, Any] = Depends(require_admin)):
    if not await InviteServiceV2(db).revoke(invite_id):
        raise HTTPException(status_code=404, detail="Invite not found")
    await MemberAdminServiceV2(db).audit(admin, "invite_revoke", None, {"invite_id": invite_id})
    return {"status": "revoked", "id": invite_id}


class SuspendRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    reason: str = Field(min_length=1, max_length=500)


class RoleChange(BaseModel):
    model_config = ConfigDict(extra="ignore")
    add: list[str] = Field(default_factory=list, max_length=10)
    remove: list[str] = Field(default_factory=list, max_length=10)


@router.get("/members")
async def list_members(limit: int = Query(100, ge=1, le=500), admin: dict[str, Any] = Depends(require_admin)):
    return {"members": await MemberAdminServiceV2(db).list_members(limit)}


@router.post("/members/{user_id}/suspend")
async def suspend_member(user_id: str, body: SuspendRequest, admin: dict[str, Any] = Depends(require_admin)):
    return {"user": await MemberAdminServiceV2(db).suspend(admin, user_id, body.reason)}


@router.post("/members/{user_id}/reinstate")
async def reinstate_member(user_id: str, admin: dict[str, Any] = Depends(require_admin)):
    return {"user": await MemberAdminServiceV2(db).reinstate(admin, user_id)}


@router.post("/members/{user_id}/roles")
async def set_member_roles(user_id: str, body: RoleChange, admin: dict[str, Any] = Depends(require_admin)):
    return {"user": await MemberAdminServiceV2(db).set_roles(admin, user_id, set(body.add), set(body.remove))}


@router.get("/audit")
async def list_audit(limit: int = Query(100, ge=1, le=500), admin: dict[str, Any] = Depends(require_admin)):
    return {"audit": await MemberAdminServiceV2(db).list_audit(limit)}


@router.get("/client-ip")
async def client_ip_resolution(request: Request, admin: dict[str, Any] = Depends(require_admin)):
    """What the server believes this request's address is, for checking TRUSTED_PROXY_IPS after a deploy.

    Behind a proxy, `resolved` must be your own public IP. If it is the proxy's address, add the proxy's
    range (the `peer` value) to TRUSTED_PROXY_IPS.
    """
    peer = request.client.host if request.client else None
    return {
        "peer": peer,
        "x_forwarded_for": request.headers.get("x-forwarded-for"),
        "resolved": client_ip(request),
        "trusted_proxy_count": len(SETTINGS.trusted_proxy_ips),
        "proxy_resolution_ok": proxy_resolution_ok(),
    }
