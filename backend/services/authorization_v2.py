from collections.abc import Iterable
from enum import Enum
from typing import Any


class Scope(str, Enum):
    TRADING_PAPER = "trading:paper"
    TRADING_LIVE_PREVIEW = "trading:live-preview"
    TRADING_LIVE_EXECUTE = "trading:live-execute"
    OPS_READINESS = "ops:readiness"
    OPS_INDEXES = "ops:indexes"
    OPS_HALT = "ops:halt"
    ADMIN_ROLES = "admin:roles"
    ADMIN_ALL = "admin:*"


class Role(str, Enum):
    MEMBER = "member"
    USER = "member"  # alias: documents stored before M2 say "user"
    TRADER = "trader"
    ADMIN = "admin"


DEFAULT_USER_SCOPES = {
    Scope.TRADING_PAPER.value,
    Scope.TRADING_LIVE_PREVIEW.value,
    Scope.OPS_READINESS.value,
    Scope.OPS_HALT.value,
}

ROLE_SCOPES = {
    Role.MEMBER.value: DEFAULT_USER_SCOPES,
    Role.TRADER.value: DEFAULT_USER_SCOPES | {Scope.TRADING_LIVE_EXECUTE.value},
    Role.ADMIN.value: {Scope.ADMIN_ALL.value},
}


def normalize_values(values: Iterable[Any] | None) -> set[str]:
    return {str(value).strip() for value in (values or []) if str(value).strip()}


def normalize_roles(user: dict[str, Any]) -> set[str]:
    roles = {Role.MEMBER.value if role == "user" else role for role in normalize_values(user.get("roles"))}
    return roles or {Role.MEMBER.value}


def is_admin(user: dict[str, Any]) -> bool:
    return Role.ADMIN.value in normalize_roles(user)


def explicit_scopes(user: dict[str, Any]) -> set[str]:
    return normalize_values(user.get("scopes"))


def effective_scopes(user: dict[str, Any]) -> set[str]:
    roles = normalize_roles(user)
    scopes = explicit_scopes(user)
    for role in roles:
        scopes |= set(ROLE_SCOPES.get(role, set()))
    return scopes


def has_scope(user: dict[str, Any], required_scope: str) -> bool:
    scopes = effective_scopes(user)
    return Scope.ADMIN_ALL.value in scopes or required_scope in scopes


def public_user(user: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": user["id"],
        "email": user["email"],
        "roles": sorted(normalize_roles(user)),
        "scopes": sorted(effective_scopes(user)),
    }
