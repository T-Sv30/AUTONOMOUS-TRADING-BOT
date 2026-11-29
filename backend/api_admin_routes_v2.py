from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app_state import db
from auth_core import get_current_user
from services.authorization_v2 import is_admin
from services.invite_service_v2 import InviteServiceV2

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
    return {"code": code, "invite": invite}


@router.get("/invites")
async def list_invites(limit: int = Query(100, ge=1, le=500), admin: dict[str, Any] = Depends(require_admin)):
    return {"invites": await InviteServiceV2(db).list(limit)}


@router.post("/invites/{invite_id}/revoke")
async def revoke_invite(invite_id: str, admin: dict[str, Any] = Depends(require_admin)):
    if not await InviteServiceV2(db).revoke(invite_id):
        raise HTTPException(status_code=404, detail="Invite not found")
    return {"status": "revoked", "id": invite_id}
