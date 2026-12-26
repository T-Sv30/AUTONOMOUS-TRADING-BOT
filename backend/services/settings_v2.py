import logging
import os
from enum import Enum
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from services.client_ip_v2 import parse_trusted_proxies
from services.env_numbers_v2 import LIVE_ORDER_TIMEOUT_MAX_SECONDS, env_number
from services.market_data_service import resolve_market_data_source

logger = logging.getLogger(__name__)
_jwt_expire_hours_warned = False  # the JWT_EXPIRE_HOURS deprecation warning is logged once per process


KILL_SWITCH_OFF_VALUES = frozenset({"0", "false", "no", "off"})


def parse_kill_switch(value: str | None) -> bool:
    """Fail closed: the live order kill switch is on unless explicitly set false.

    Unset, empty and malformed values all mean on. Only 0/false/no/off turn it off.
    """
    if value is None:
        return True
    return value.strip().lower() not in KILL_SWITCH_OFF_VALUES


# Secrets that may come from a mounted file: NAME_FILE=/path sets NAME from the file's contents.
FILE_BACKED_SECRETS = (
    "JWT_SECRET",
    "MONGO_URL",
    "CREDENTIALS_PUBLIC_KEY_B64",
    "CREDENTIALS_PRIVATE_KEY_B64",
    "COINBASE_EXCHANGE_API_KEY",
    "COINBASE_EXCHANGE_API_SECRET",
    "COINBASE_EXCHANGE_PASSPHRASE",
    "LIVE_APPROVAL_TOKEN",
)


def load_secret_files(environ=None) -> list[str]:
    """Copy each NAME_FILE's contents into NAME, before settings are read.

    It writes into the environment so the few modules that read a secret with os.getenv see it too.
    Setting both NAME and NAME_FILE is an error, and so is a file that cannot be read. Errors name the
    variable and the path, never the contents. Returns the names that were loaded.
    """
    environ = os.environ if environ is None else environ
    loaded = []
    for name in FILE_BACKED_SECRETS:
        path = environ.get(f"{name}_FILE", "").strip()
        if not path:
            continue
        try:
            with open(path, encoding="utf-8") as handle:
                value = handle.read().strip()
        except OSError as exc:
            raise ValueError(f"{name}_FILE points to {path!r}, which cannot be read ({exc.__class__.__name__})") from None
        if not value:
            raise ValueError(f"{name}_FILE points to {path!r}, which is empty")
        current = environ.get(name, "").strip()
        # Equal means an earlier call loaded this file; anything else is two conflicting sources.
        if current and current != value:
            raise ValueError(f"Set {name} or {name}_FILE, not both")
        environ[name] = value
        loaded.append(name)
    return loaded


class RuntimeRole(str, Enum):
    API = "api"
    WORKER = "worker"
    ALL = "all"
    INDEXES = "indexes"


class TradingMode(str, Enum):
    PAPER = "paper"
    LIVE_READONLY = "live-readonly"
    LIVE_TRADING = "live-trading"


class SettingsV2(BaseModel):
    """Typed, validated runtime settings.

    This class deliberately avoids logging raw secrets. Use `redacted_report()`
    for diagnostics/readiness output.
    """

    # hide_input_in_errors: a ValidationError (for example the private-key placement check) must not echo secret values.
    model_config = ConfigDict(extra="ignore", validate_assignment=True, hide_input_in_errors=True)

    debug: bool = False
    market_data_source: str = "live"
    trading_mode: TradingMode = TradingMode.PAPER
    runtime_role: RuntimeRole = RuntimeRole.API
    run_mongo_index_bootstrap: bool = False
    api_embed_bot_manager: bool = False

    # Credential vault: the API process may only seal (public key); only the worker holds the private key.
    credentials_public_key_b64: str = ""
    # Secret fields are repr=False so repr(settings), tracebacks and debuggers never show them.
    credentials_private_key_b64: str = Field(default="", repr=False)

    jwt_secret: str = Field(default="", repr=False)
    # Reverse proxies whose X-Forwarded-For is believed (IPs or CIDR ranges). Empty means trust no header.
    trusted_proxy_ips: list[str] = Field(default_factory=list)
    # Access token lifetime is short; the refresh cookie keeps members signed in. Revocation is per user through token_version.
    access_token_minutes: int = Field(default=15, ge=5, le=60)
    refresh_token_days: int = Field(default=14, ge=1, le=30)
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:3000"])
    mongo_url: str = Field(default="mongodb://localhost:27017", repr=False)  # may carry a password
    db_name: str = "trading_bot"

    ops_admin_enabled: bool = False
    ops_admin_emails: set[str] = Field(default_factory=set)

    coinbase_exchange_url: str = "https://api.exchange.coinbase.com"
    coinbase_exchange_api_key: str = ""
    coinbase_exchange_api_secret: str = Field(default="", repr=False)
    coinbase_exchange_passphrase: str = Field(default="", repr=False)

    live_trading_enabled: bool = False
    live_execution_adapter: str = "disabled"
    live_allowed_symbols: list[str] = Field(default_factory=lambda: ["BTC-USD", "ETH-USD"])
    live_max_order_notional_usd: float = 25.0
    live_manual_approval_required: bool = True
    live_approval_token: str = Field(default="", repr=False)
    coinbase_live_order_kill_switch: bool = True

    # Bounded numeric settings; from_env reads them through env_number, which names the variable on a bad value.
    market_data_timeout_seconds: float = Field(default=10.0, ge=1, le=120)
    sim_spread_bps: float = Field(default=2.0, ge=0, le=100)
    paper_extra_slippage_bps: float = Field(default=0.0, ge=0, le=100)
    paper_fallback_spread_bps: float = Field(default=2.0, ge=0, le=100)
    live_order_timeout_seconds: float = Field(default=10.0, ge=1, le=LIVE_ORDER_TIMEOUT_MAX_SECONDS)
    risk_metrics_retention_days: int = Field(default=30, ge=1, le=3650)
    # Operator caps on the cumulative live limits (services/live_limits_v2.py).
    live_max_daily_loss_usd: float = Field(default=10.0, ge=0.01, le=10000)
    live_max_daily_notional_usd: float = Field(default=50.0, ge=1, le=100000)
    live_max_open_exposure_usd: float = Field(default=50.0, ge=1, le=100000)
    live_max_orders_per_day: int = Field(default=20, ge=1, le=1000)
    live_max_open_orders: int = Field(default=1, ge=1, le=20)
    # M3 task 10a: per-member live-request queue plumbing. Lease must outlive the whole pre-send + post-send +
    # booking budget, so settings load refuses anything below 90 s. Approved-orphan sweep and the resolver-startup
    # budget bound the sweeper loops.
    live_request_lease_seconds: int = Field(default=90, ge=90, le=3600)
    approved_orphan_seconds: int = Field(default=120, ge=1, le=3600)
    resolver_startup_budget_seconds: int = Field(default=120, ge=1, le=3600)

    @staticmethod
    def env_bool(name: str, default: bool = False) -> bool:
        value = os.getenv(name)
        if value is None:
            return default
        return value.strip().lower() in {"1", "true", "yes", "on"}

    @staticmethod
    def parse_csv(value: str) -> list[str]:
        return [item.strip() for item in str(value or "").split(",") if item.strip()]

    @classmethod
    def from_env(cls) -> "SettingsV2":
        global _jwt_expire_hours_warned
        load_secret_files()
        if os.getenv("JWT_EXPIRE_HOURS", "").strip() and not _jwt_expire_hours_warned:
            _jwt_expire_hours_warned = True
            logger.warning("JWT_EXPIRE_HOURS is deprecated and ignored; set ACCESS_TOKEN_MINUTES (and REFRESH_TOKEN_DAYS) instead.")
        debug = cls.env_bool("DEBUG", False)
        raw_role = os.getenv("RUNTIME_ROLE", "all" if debug else "api")
        runtime_role = RuntimeRole(str(raw_role).strip().lower())
        return cls(
            debug=debug,
            market_data_source=resolve_market_data_source(),
            trading_mode=TradingMode(os.getenv("TRADING_MODE", "paper")),
            runtime_role=runtime_role,
            run_mongo_index_bootstrap=cls.env_bool("RUN_MONGO_INDEX_BOOTSTRAP", debug),
            api_embed_bot_manager=cls.env_bool("API_EMBED_BOT_MANAGER", debug or runtime_role == RuntimeRole.ALL),
            credentials_public_key_b64=os.getenv("CREDENTIALS_PUBLIC_KEY_B64", "").strip(),
            credentials_private_key_b64=os.getenv("CREDENTIALS_PRIVATE_KEY_B64", "").strip(),
            jwt_secret=os.getenv("JWT_SECRET") or ("local-debug-placeholder" if debug else ""),
            access_token_minutes=env_number("ACCESS_TOKEN_MINUTES"),
            refresh_token_days=env_number("REFRESH_TOKEN_DAYS"),
            cors_origins=cls.parse_csv(os.getenv("CORS_ORIGINS", "http://localhost:3000")),
            trusted_proxy_ips=cls.parse_csv(os.getenv("TRUSTED_PROXY_IPS", "")),
            mongo_url=os.getenv("MONGO_URL", "mongodb://localhost:27017"),
            db_name=os.getenv("DB_NAME", "trading_bot"),
            ops_admin_enabled=cls.env_bool("OPS_ADMIN_ENABLED", False),
            ops_admin_emails={email.lower() for email in cls.parse_csv(os.getenv("OPS_ADMIN_EMAILS", ""))},
            coinbase_exchange_url=os.getenv("COINBASE_EXCHANGE_URL", "https://api.exchange.coinbase.com"),
            coinbase_exchange_api_key=os.getenv("COINBASE_EXCHANGE_API_KEY", ""),
            coinbase_exchange_api_secret=os.getenv("COINBASE_EXCHANGE_API_SECRET", ""),
            coinbase_exchange_passphrase=os.getenv("COINBASE_EXCHANGE_PASSPHRASE", ""),
            live_trading_enabled=cls.env_bool("LIVE_TRADING_ENABLED", False),
            live_execution_adapter=os.getenv("LIVE_EXECUTION_ADAPTER", "disabled"),
            live_allowed_symbols=cls.parse_csv(os.getenv("LIVE_ALLOWED_SYMBOLS", "BTC-USD,ETH-USD")) or ["BTC-USD", "ETH-USD"],
            live_max_order_notional_usd=float(os.getenv("LIVE_MAX_ORDER_NOTIONAL_USD", "25") or 25),
            live_manual_approval_required=cls.env_bool("LIVE_MANUAL_APPROVAL_REQUIRED", True),
            live_approval_token=os.getenv("LIVE_APPROVAL_TOKEN", ""),
            coinbase_live_order_kill_switch=parse_kill_switch(os.getenv("COINBASE_LIVE_ORDER_KILL_SWITCH")),
            market_data_timeout_seconds=env_number("MARKET_DATA_TIMEOUT_SECONDS"),
            sim_spread_bps=env_number("SIM_SPREAD_BPS"),
            paper_extra_slippage_bps=env_number("PAPER_EXTRA_SLIPPAGE_BPS"),
            paper_fallback_spread_bps=env_number("PAPER_FALLBACK_SPREAD_BPS"),
            live_order_timeout_seconds=env_number("LIVE_ORDER_TIMEOUT_SECONDS"),
            risk_metrics_retention_days=env_number("RISK_METRICS_RETENTION_DAYS"),
            live_max_daily_loss_usd=env_number("LIVE_MAX_DAILY_LOSS_USD"),
            live_max_daily_notional_usd=env_number("LIVE_MAX_DAILY_NOTIONAL_USD"),
            live_max_open_exposure_usd=env_number("LIVE_MAX_OPEN_EXPOSURE_USD"),
            live_max_orders_per_day=env_number("LIVE_MAX_ORDERS_PER_DAY"),
            live_max_open_orders=env_number("LIVE_MAX_OPEN_ORDERS"),
            live_request_lease_seconds=env_number("LIVE_REQUEST_LEASE_SECONDS"),
            approved_orphan_seconds=env_number("APPROVED_ORPHAN_SECONDS"),
            resolver_startup_budget_seconds=env_number("RESOLVER_STARTUP_BUDGET_SECONDS"),
        )

    @field_validator("trusted_proxy_ips")
    @classmethod
    def validate_trusted_proxy_ips(cls, values: list[str]) -> list[str]:
        parse_trusted_proxies(values)
        return values

    @property
    def trusted_proxy_networks(self):
        return parse_trusted_proxies(self.trusted_proxy_ips)

    @field_validator("cors_origins")
    @classmethod
    def validate_cors_origins(cls, origins: list[str], info):
        debug = bool(info.data.get("debug", False))
        if not origins:
            raise ValueError("CORS_ORIGINS must include at least one explicit origin")
        if "*" in origins and not debug:
            raise ValueError("Wildcard CORS is only allowed when DEBUG=True")
        for origin in origins:
            if origin == "*" and debug:
                continue
            parsed = urlparse(origin)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError(f"Invalid CORS origin {origin!r}; expected absolute http(s) origin")
            if not debug and origin.startswith("http://") and "localhost" not in origin and "127.0.0.1" not in origin:
                raise ValueError("Production CORS origins must use https unless localhost-only")
        return origins

    @field_validator("jwt_secret")
    @classmethod
    def validate_jwt_secret(cls, secret: str, info):
        debug = bool(info.data.get("debug", False))
        if debug:
            return secret
        if not secret:
            raise ValueError("JWT_SECRET must be configured unless DEBUG=True")
        if len(secret) < 32:
            raise ValueError("JWT_SECRET must be at least 32 characters when DEBUG=False")
        weak_values = {"secret", "password", "changeme", "replace-me", "local-debug-placeholder"}
        if secret.strip().lower() in weak_values:
            raise ValueError("JWT_SECRET is too weak for production use")
        return secret

    @model_validator(mode="after")
    def validate_live_invariants(self) -> "SettingsV2":
        if self.live_trading_enabled and self.trading_mode != TradingMode.LIVE_TRADING:
            raise ValueError("LIVE_TRADING_ENABLED may only be true when TRADING_MODE=live-trading")
        if self.trading_mode == TradingMode.LIVE_READONLY and self.live_trading_enabled:
            raise ValueError("LIVE_TRADING_ENABLED must be false in live-readonly mode")
        if self.trading_mode == TradingMode.LIVE_TRADING:
            if self.live_execution_adapter != "coinbase_exchange_v2":
                raise ValueError("LIVE_EXECUTION_ADAPTER must be coinbase_exchange_v2 in live-trading mode")
            if self.live_manual_approval_required and not self.live_approval_token:
                raise ValueError("LIVE_APPROVAL_TOKEN must be configured when manual live approval is required")
        return self

    @model_validator(mode="after")
    def validate_credential_key_placement(self) -> "SettingsV2":
        if (
            not self.debug
            and self.credentials_private_key_b64
            and self.runtime_role not in (RuntimeRole.WORKER, RuntimeRole.ALL)
        ):
            raise ValueError(
                "CREDENTIALS_PRIVATE_KEY_B64 may only be set on the worker (or combined 'all') process; "
                f"runtime role is {self.runtime_role.value}"
            )
        return self

    @staticmethod
    def secret_report(value: str) -> dict[str, Any]:
        return {
            "configured": bool(value),
            "length": len(value or ""),
            "redacted": "***" if value else "",
        }

    def redacted_report(self) -> dict[str, Any]:
        return {
            "debug": self.debug,
            "market_data_source": self.market_data_source,
            "trading_mode": self.trading_mode.value,
            "runtime_role": self.runtime_role.value,
            "run_mongo_index_bootstrap": self.run_mongo_index_bootstrap,
            "api_embed_bot_manager": self.api_embed_bot_manager,
            "cors_origins": self.cors_origins,
            "mongo": {"url_configured": bool(self.mongo_url), "db_name": self.db_name},
            "jwt_secret": self.secret_report(self.jwt_secret),
            "ops_admin": {"enabled": self.ops_admin_enabled, "email_count": len(self.ops_admin_emails)},
            "coinbase": {
                "exchange_url": self.coinbase_exchange_url,
                "api_key": self.secret_report(self.coinbase_exchange_api_key),
                "api_secret": self.secret_report(self.coinbase_exchange_api_secret),
                "passphrase": self.secret_report(self.coinbase_exchange_passphrase),
            },
            "live_trading": {
                "enabled": self.live_trading_enabled,
                "execution_adapter": self.live_execution_adapter,
                "allowed_symbols": self.live_allowed_symbols,
                "max_order_notional_usd": self.live_max_order_notional_usd,
                "max_daily_loss_usd": self.live_max_daily_loss_usd,
                "max_daily_notional_usd": self.live_max_daily_notional_usd,
                "max_open_exposure_usd": self.live_max_open_exposure_usd,
                "max_orders_per_day": self.live_max_orders_per_day,
                "max_open_orders": self.live_max_open_orders,
                "manual_approval_required": self.live_manual_approval_required,
                "approval_token": self.secret_report(self.live_approval_token),
                "coinbase_live_order_kill_switch": self.coinbase_live_order_kill_switch,
            },
        }


SETTINGS = SettingsV2.from_env()
if SETTINGS.debug and SETTINGS.jwt_secret == "local-debug-placeholder":  # noqa: S105 - detects the placeholder, not a secret  # nosec B105
    logger.warning("Using local DEBUG JWT placeholder. Set JWT_SECRET before deployment.")
