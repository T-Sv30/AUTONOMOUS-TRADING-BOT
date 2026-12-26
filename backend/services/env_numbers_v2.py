"""Bounded numeric settings read from the environment.

One table, used by SettingsV2 at startup and by the services that read these values,
so a malformed or out-of-range value fails with the variable named instead of
silently falling back to a default. This module imports nothing from services, so
market_data_service and settings_v2 can both use it without an import cycle.
"""

import math
import os
from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class NumericSetting:
    kind: type
    default: float
    minimum: float
    maximum: float


# Half the live_limits lock TTL (60 s): the other half is left for the read-back and the fill booking.
LIVE_ORDER_TIMEOUT_MAX_SECONDS = 30

NUMERIC_SETTINGS: dict[str, NumericSetting] = {
    "MARKET_DATA_TIMEOUT_SECONDS": NumericSetting(float, 10.0, 1, 120),
    "SIM_SPREAD_BPS": NumericSetting(float, 2.0, 0, 100),
    "PAPER_EXTRA_SLIPPAGE_BPS": NumericSetting(float, 0.0, 0, 100),
    "PAPER_FALLBACK_SPREAD_BPS": NumericSetting(float, 2.0, 0, 100),
    # Capped well under the 60 s live_limits lock TTL (live_limits_v2.LIMITS_LOCK_TTL_SECONDS), which covers the
    # whole submit and the fill booking: a longer request could outlive the lock and let a second order in.
    "LIVE_ORDER_TIMEOUT_SECONDS": NumericSetting(float, 10.0, 1, LIVE_ORDER_TIMEOUT_MAX_SECONDS),
    "RISK_METRICS_RETENTION_DAYS": NumericSetting(int, 30, 1, 3650),
    "ACCESS_TOKEN_MINUTES": NumericSetting(int, 15, 5, 60),
    "REFRESH_TOKEN_DAYS": NumericSetting(int, 14, 1, 30),
    # Operator caps on cumulative live limits; a member may set lower values, never higher (services/live_limits_v2.py).
    "LIVE_MAX_DAILY_LOSS_USD": NumericSetting(float, 10.0, 0.01, 10000),
    "LIVE_MAX_DAILY_NOTIONAL_USD": NumericSetting(float, 50.0, 1, 100000),
    "LIVE_MAX_OPEN_EXPOSURE_USD": NumericSetting(float, 50.0, 1, 100000),
    "LIVE_MAX_ORDERS_PER_DAY": NumericSetting(int, 20, 1, 1000),
    "LIVE_MAX_OPEN_ORDERS": NumericSetting(int, 1, 1, 20),
    # M3 task 10a: per-member live-request queue. The lease must outlive the full pre-send (10 s load_markets) +
    # post-send (<= 30 s) + fill booking budget, so startup refuses anything below 90 s. The approved-orphan
    # sweep and the resolver-startup budget are time windows the sweepers run within.
    "LIVE_REQUEST_LEASE_SECONDS": NumericSetting(int, 90, 90, 3600),
    "APPROVED_ORPHAN_SECONDS": NumericSetting(int, 120, 1, 3600),
    "RESOLVER_STARTUP_BUDGET_SECONDS": NumericSetting(int, 120, 1, 3600),
}


def env_number(name: str, environ: Mapping[str, str] | None = None) -> float | int:
    """Return the validated value of ``name``; unset or blank means the default."""
    spec = NUMERIC_SETTINGS[name]
    environ = os.environ if environ is None else environ
    raw = environ.get(name)
    if raw is None or not raw.strip():
        return spec.kind(spec.default)
    try:
        value = spec.kind(raw.strip())
    except ValueError:
        kind = "an integer" if spec.kind is int else "a number"
        raise ValueError(f"{name}={raw!r} is not {kind}") from None
    if not math.isfinite(value) or not spec.minimum <= value <= spec.maximum:
        raise ValueError(f"{name}={raw!r} is out of range; allowed {spec.kind(spec.minimum)} to {spec.kind(spec.maximum)}")
    return value
