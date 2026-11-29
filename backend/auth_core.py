import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from fastapi import Depends, HTTPException, Response
from fastapi.security import HTTPAuthorizationCredentials
from jwt import ExpiredSignatureError, InvalidTokenError
from pydantic import BaseModel, ConfigDict, EmailStr, Field
from pymongo.errors import DuplicateKeyError

from app_state import db, logger, pwd_context, security
from runtime_config import ACCESS_TOKEN_MINUTES, DEBUG, JWT_SECRET, OPS_ADMIN_EMAILS, REFRESH_TOKEN_DAYS
from services.admin_bootstrap_v2 import AdminBootstrapV2
from services.authorization_v2 import public_user
from services.invite_service_v2 import TERMS_VERSION, InviteServiceV2
from services.refresh_token_service_v2 import RefreshTokenServiceV2

AUTH_FAILURE_WINDOW_MINUTES = 15
AUTH_FAILURE_LIMIT = 8  # per (email, ip) pair: another IP cannot lock the owner out
AUTH_IP_FAILURE_LIMIT = 30  # per IP across all emails: one IP cannot spray many accounts
# One answer for every signup failure, so signup does not reveal which emails are registered.
SIGNUP_FAILED_DETAIL = "Could not create account"
REFRESH_COOKIE = "refresh_token"
REFRESH_COOKIE_PATH = "/api/auth"


class User(BaseModel):
    model_config = ConfigDict(extra="ignore")
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    email: EmailStr
    password_hash: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class UserCreate(BaseModel):
    email: EmailStr
    password: str = Field(min_length=12, max_length=256)
    invite_code: str | None = Field(default=None, max_length=256)
    accept_terms: bool = False


class UserLogin(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=256)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"  # noqa: S105 - OAuth token type label, not a secret
    user: dict[str, Any]


def normalize_email(email: str) -> str:
    return str(email).lower().strip()


def create_access_token(data: dict) -> str:
    to_encode = data.copy()
    to_encode.update({"exp": datetime.now(UTC) + timedelta(minutes=ACCESS_TOKEN_MINUTES)})
    return jwt.encode(to_encode, JWT_SECRET, algorithm="HS256")


def set_refresh_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        REFRESH_COOKIE,
        token,
        httponly=True,
        samesite="strict",
        path=REFRESH_COOKIE_PATH,
        max_age=REFRESH_TOKEN_DAYS * 86400,
        secure=not DEBUG,
    )


def clear_refresh_cookie(response: Response) -> None:
    response.delete_cookie(REFRESH_COOKIE, path=REFRESH_COOKIE_PATH, httponly=True, samesite="strict", secure=not DEBUG)


async def start_session(response: Response, user_id: str) -> None:
    """Begin a new refresh-token family for a fresh signup or login and set its cookie."""
    set_refresh_cookie(response, await RefreshTokenServiceV2(db).issue(user_id))


def token_for(user: dict[str, Any]) -> str:
    # tv is the user's token_version; logout-all bumps it, which revokes every older token.
    return create_access_token({"user_id": user["id"], "email": user["email"], "tv": int(user.get("token_version", 0))})


def token_version_matches(payload: dict[str, Any], user: dict[str, Any]) -> bool:
    # Tokens and users from before token versions count as version 0.
    return payload.get("tv", 0) == user.get("token_version", 0)


def verify_token(token: str):
    try:
        return jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
    except ExpiredSignatureError:
        logger.info("Rejected expired JWT")
        return None
    except InvalidTokenError as exc:
        logger.warning("Rejected invalid JWT: %s", exc.__class__.__name__)
        return None


def auth_failure_cutoff() -> datetime:
    return datetime.now(UTC) - timedelta(minutes=AUTH_FAILURE_WINDOW_MINUTES)


async def recent_auth_failures(email: str, ip: str) -> int:
    return await db.auth_failures.count_documents({"email": email, "ip": ip, "created_at_ts": {"$gte": auth_failure_cutoff()}})


async def recent_ip_failures(ip: str) -> int:
    return await db.auth_failures.count_documents({"ip": ip, "created_at_ts": {"$gte": auth_failure_cutoff()}})


async def record_auth_failure(email: str, ip: str) -> None:
    now = datetime.now(UTC)
    # created_at_ts is a BSON date for the TTL index; created_at stays for existing readers.
    await db.auth_failures.insert_one({"email": email, "ip": ip, "created_at": now.isoformat(), "created_at_ts": now})


async def clear_auth_failures(email: str, ip: str) -> None:
    # Only this pair: a success from the owner's IP must not reset an attacker's counter elsewhere.
    await db.auth_failures.delete_many({"email": email, "ip": ip})


async def enforce_auth_throttle(email: str, ip: str) -> None:
    if await recent_auth_failures(email, ip) >= AUTH_FAILURE_LIMIT or await recent_ip_failures(ip) >= AUTH_IP_FAILURE_LIMIT:
        raise HTTPException(status_code=429, detail="Too many failed login attempts. Try again later.")


async def get_current_user(credentials: HTTPAuthorizationCredentials = Depends(security)):
    payload = verify_token(credentials.credentials)
    if not payload or "user_id" not in payload:
        raise HTTPException(status_code=401, detail="Invalid token")

    user = await db.users.find_one({"id": payload["user_id"]}, {"_id": 0})
    if not user:
        raise HTTPException(status_code=401, detail="User not found")
    # Before the token_version check: suspension bumps the version, and the member must still see 403.
    if user.get("status") == "suspended":
        raise HTTPException(status_code=403, detail="Account suspended")
    if not token_version_matches(payload, user):
        raise HTTPException(status_code=401, detail="Token revoked")
    return user


async def reject_signup(email: str, ip: str, cause: Exception | None = None):
    await record_auth_failure(email, ip)
    raise HTTPException(status_code=400, detail=SIGNUP_FAILED_DETAIL) from cause


async def signup(user_data: UserCreate, ip: str):
    email = normalize_email(user_data.email)
    await enforce_auth_throttle(email, ip)
    if not user_data.accept_terms:
        await reject_signup(email, ip)
    existing = await db.users.find_one({"email": email})
    if existing:
        await reject_signup(email, ip)

    user = User(email=email, password_hash=pwd_context.hash(user_data.password))
    user_dict = user.model_dump()
    user_dict["email"] = normalize_email(user_dict["email"])
    user_dict["created_at"] = user_dict["created_at"].isoformat()
    user_dict["token_version"] = 0
    user_dict["status"] = "active"

    bootstrap = AdminBootstrapV2(db, OPS_ADMIN_EMAILS)
    invites = InviteServiceV2(db)
    invite: dict[str, Any] | None = None
    claimed_bootstrap = False
    if user_data.invite_code:
        invite = await invites.claim(user_data.invite_code, email, used_by=user.id)
        if not invite:
            await reject_signup(email, ip)
        user_dict["invited_by"] = invite["created_by"]
    else:
        # Only a fresh deployment lets someone in without an invite, and only the winner of the claim.
        if not await bootstrap.may_sign_up_without_invite(email) or not await bootstrap.claim_first_admin(user.id):
            await reject_signup(email, ip)
        claimed_bootstrap = True
        user_dict["roles"] = ["admin"]
        user_dict["invited_by"] = None
    user_dict["terms_version"] = TERMS_VERSION
    user_dict["terms_accepted_at"] = datetime.now(UTC).isoformat()

    try:
        await db.users.insert_one(user_dict)
    except Exception as exc:
        # Give back what was claimed, so a failed signup burns neither the invite nor the one-time admin claim.
        if invite:
            await invites.release(invite["id"])
        if claimed_bootstrap:
            await bootstrap.release_first_admin()
        if isinstance(exc, DuplicateKeyError):
            # A concurrent signup with the same email won the uniq_users_email index.
            await reject_signup(email, ip, cause=exc)
        raise

    config = {
        "user_id": user.id,
        "is_active": False,
        "max_daily_loss": 0.015,
        "risk_target_vol": 0.10,
        "symbols": ["BTC-USD", "ETH-USD"],
        "updated_at": datetime.now(UTC).isoformat(),
    }
    await db.bot_configs.insert_one(config)
    await clear_auth_failures(email, ip)

    user_dict = await bootstrap.apply_env_admin(user_dict)
    return TokenResponse(access_token=token_for(user_dict), user=public_user(user_dict))


async def login(credentials: UserLogin, ip: str):
    email = normalize_email(credentials.email)
    await enforce_auth_throttle(email, ip)
    user = await db.users.find_one({"email": email}, {"_id": 0})
    if not user or user.get("status") == "suspended" or not pwd_context.verify(credentials.password, user["password_hash"]):
        await record_auth_failure(email, ip)
        raise HTTPException(status_code=401, detail="Invalid credentials")

    await clear_auth_failures(email, ip)
    user = await AdminBootstrapV2(db, OPS_ADMIN_EMAILS).apply_env_admin(user)
    return TokenResponse(access_token=token_for(user), user=public_user(user))


async def refresh_session(token: str | None, response: Response) -> TokenResponse | None:
    """Rotate the refresh cookie. None means the caller must answer 401 and clear the cookie."""
    rotated = await RefreshTokenServiceV2(db).rotate(token) if token else None
    if rotated is None:
        return None
    user_id, new_token = rotated
    user = await db.users.find_one({"id": user_id}, {"_id": 0})
    if not user or user.get("status") == "suspended":
        await RefreshTokenServiceV2(db).revoke_user(user_id)
        return None
    set_refresh_cookie(response, new_token)
    return TokenResponse(access_token=token_for(user), user=public_user(user))


async def logout_all(user: dict[str, Any]) -> dict[str, Any]:
    """Revoke every token issued to the user so far by bumping token_version."""
    await db.users.update_one({"id": user["id"]}, {"$inc": {"token_version": 1}})
    await RefreshTokenServiceV2(db).revoke_user(user["id"])
    return {"status": "ok", "detail": "All existing sessions were signed out"}
