"""Per-route rate limits, counted in MongoDB so every API replica shares one count.

Each rule counts requests in fixed windows, keyed by the caller's user id or by client IP. A request over
the limit gets 429 with Retry-After and never reaches the route. A failure to count is logged and the
request proceeds: the routes behind these rules need the database anyway.
"""

import logging
import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi.responses import JSONResponse
from pymongo import ReturnDocument
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

import app_state
from auth_core import verify_token
from services.api_errors_v2 import error_envelope, request_id_from
from services.client_ip_v2 import client_ip
from services.structured_logging import log_event

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RateLimitRule:
    name: str
    method: str
    path: str
    per: str  # "user" (falls back to IP without a valid token) or "ip"
    limit: int
    window_seconds: int


RULES: tuple[RateLimitRule, ...] = (
    # Every connect or rotate sends a signed request to Coinbase or Kraken from the server's IP.
    RateLimitRule("exchange_key_connect", "POST", "/api/exchange-keys", per="user", limit=10, window_seconds=3600),
    # Legitimate clients refresh about once per 15 minutes per tab; this only stops floods.
    RateLimitRule("auth_refresh", "POST", "/api/auth/refresh", per="ip", limit=120, window_seconds=300),
)

_instances = 0


def limiter_installed() -> bool:
    """True once a RateLimitMiddlewareV2 has been built into a running app's middleware stack."""
    return _instances > 0


def app_has_rate_limiter(app) -> bool:
    return any(getattr(middleware, "cls", None) is RateLimitMiddlewareV2 for middleware in getattr(app, "user_middleware", []))


def subject_for(rule: RateLimitRule, request: Request) -> str:
    if rule.per == "user":
        header = request.headers.get("authorization", "")
        if header.lower().startswith("bearer "):
            payload = verify_token(header[7:].strip())
            if payload and payload.get("user_id"):
                return f"user:{payload['user_id']}"
    return f"ip:{client_ip(request)}"


async def hit(db, rule: RateLimitRule, subject: str, now: float | None = None) -> tuple[int, int]:
    """Count one request. Returns (count in this window, seconds until the window resets)."""
    current = time.time() if now is None else now
    window_start = math.floor(current / rule.window_seconds) * rule.window_seconds
    window_end = window_start + rule.window_seconds
    doc = await db.rate_limits.find_one_and_update(
        {"_id": f"{rule.name}|{subject}|{window_start}"},
        # expires_at is a BSON date so the TTL index can drop finished windows.
        {"$inc": {"count": 1}, "$setOnInsert": {"rule": rule.name, "expires_at": datetime.fromtimestamp(window_end, UTC)}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return int((doc or {}).get("count", 1)), max(1, math.ceil(window_end - current))


class RateLimitMiddlewareV2(BaseHTTPMiddleware):
    def __init__(self, app, rules: tuple[RateLimitRule, ...] = RULES):
        global _instances
        super().__init__(app)
        self.rules = rules
        _instances += 1

    def rule_for(self, method: str, path: str) -> RateLimitRule | None:
        normalized = path.rstrip("/") or "/"
        for rule in self.rules:
            if rule.method == method and rule.path == normalized:
                return rule
        return None

    async def dispatch(self, request: Request, call_next):
        rule = self.rule_for(request.method, request.url.path)
        if rule is None:
            return await call_next(request)
        subject = subject_for(rule, request)
        try:
            count, retry_after = await hit(app_state.db, rule, subject)
        except Exception as exc:
            log_event(logger, logging.WARNING, "rate_limit_count_failed", rule=rule.name, error=exc.__class__.__name__)
            return await call_next(request)
        if count > rule.limit:
            log_event(logger, logging.WARNING, "rate_limited", rule=rule.name, subject_kind=subject.split(":", 1)[0])
            request_id = request_id_from(request)
            return JSONResponse(
                status_code=429,
                content=error_envelope(
                    code="RATE_LIMITED",
                    message="Too many requests. Try again later.",
                    request_id=request_id,
                    details={"status_code": 429, "retry_after_seconds": retry_after},
                ),
                headers={"Retry-After": str(retry_after), "X-Request-ID": request_id},
            )
        return await call_next(request)
