import logging

import pytest
from pydantic import ValidationError

from services import market_data_service
from services.market_data_service import MarketDataService, resolve_market_data_source
from services.paper_execution_adapter_v2 import PaperExecutionAdapterV2
from services.settings_v2 import RuntimeRole, SettingsV2, TradingMode


def test_settings_redacted_report_never_exposes_secret_values():
    settings = SettingsV2(
        debug=False,
        jwt_secret="x" * 40,
        cors_origins=["https://example.com"],
        coinbase_exchange_api_key="key-value",
        coinbase_exchange_api_secret="secret-value",
        coinbase_exchange_passphrase="passphrase-value",
        live_approval_token="approval-value",
    )

    report = settings.redacted_report()
    rendered = str(report)

    assert "key-value" not in rendered
    assert "secret-value" not in rendered
    assert "passphrase-value" not in rendered
    assert "approval-value" not in rendered
    assert report["coinbase"]["api_key"]["configured"] is True
    assert report["coinbase"]["api_secret"]["redacted"] == "***"
    assert report["live_trading"]["approval_token"]["redacted"] == "***"


def test_settings_repr_never_shows_secret_values():
    secrets = {
        "credentials_private_key_b64": "PRIVATE-KEY-MARKER-0001",
        "jwt_secret": "JWT-SECRET-MARKER-0002-long-enough-for-production",
        "coinbase_exchange_api_secret": "API-SECRET-MARKER-0003",
        "coinbase_exchange_passphrase": "PASSPHRASE-MARKER-0004",
        "live_approval_token": "APPROVAL-TOKEN-MARKER-0005",
        "mongo_url": "mongodb://user:MONGO-PASSWORD-MARKER-0006@db:27017",
    }
    settings = SettingsV2(debug=False, runtime_role="worker", cors_origins=["https://example.com"], **secrets)
    for rendered in (repr(settings), str(settings)):
        for value in secrets.values():
            assert value not in rendered


def test_settings_validation_error_hides_the_private_key():
    marker = "PRIVATE-KEY-MARKER-in-a-validation-error"
    with pytest.raises(ValidationError) as exc:
        SettingsV2(debug=False, runtime_role="api", jwt_secret="x" * 40, credentials_private_key_b64=marker)
    assert "CREDENTIALS_PRIVATE_KEY_B64" in str(exc.value)
    assert marker not in str(exc.value)


def test_settings_rejects_weak_production_jwt_secret():
    with pytest.raises(ValidationError):
        SettingsV2(debug=False, jwt_secret="short", cors_origins=["https://example.com"])


def test_settings_rejects_wildcard_cors_in_production():
    with pytest.raises(ValidationError):
        SettingsV2(debug=False, jwt_secret="x" * 40, cors_origins=["*"])


def test_settings_accepts_debug_wildcard_cors():
    settings = SettingsV2(debug=True, jwt_secret="local-debug-placeholder", cors_origins=["*"])
    assert settings.cors_origins == ["*"]


def test_settings_rejects_live_enabled_outside_live_trading_mode():
    with pytest.raises(ValidationError):
        SettingsV2(
            debug=False,
            jwt_secret="x" * 40,
            cors_origins=["https://example.com"],
            trading_mode=TradingMode.PAPER,
            live_trading_enabled=True,
        )


def test_settings_requires_live_adapter_and_approval_for_live_trading():
    with pytest.raises(ValidationError):
        SettingsV2(
            debug=False,
            jwt_secret="x" * 40,
            cors_origins=["https://example.com"],
            trading_mode=TradingMode.LIVE_TRADING,
            live_trading_enabled=True,
            live_execution_adapter="disabled",
            live_manual_approval_required=True,
            live_approval_token="approval-token",
        )


def test_settings_accepts_valid_live_trading_configuration():
    settings = SettingsV2(
        debug=False,
        jwt_secret="x" * 40,
        cors_origins=["https://example.com"],
        trading_mode=TradingMode.LIVE_TRADING,
        live_trading_enabled=True,
        live_execution_adapter="coinbase_exchange_v2",
        live_manual_approval_required=True,
        live_approval_token="approval-token",
    )
    assert settings.trading_mode == TradingMode.LIVE_TRADING
    assert settings.live_trading_enabled is True


def test_settings_runtime_role_values():
    settings = SettingsV2(debug=True, runtime_role=RuntimeRole.WORKER, jwt_secret="debug", cors_origins=["http://localhost:3000"])
    assert settings.runtime_role == RuntimeRole.WORKER


@pytest.fixture
def valid_env(monkeypatch):
    monkeypatch.setenv("DEBUG", "true")
    monkeypatch.setenv("JWT_SECRET", "x" * 40)


def test_market_data_source_defaults_to_live(monkeypatch, valid_env):
    monkeypatch.delenv("MARKET_DATA_SOURCE", raising=False)
    monkeypatch.delenv("SIMULATION_MODE", raising=False)
    assert SettingsV2.from_env().market_data_source == "live"


def test_market_data_source_rejects_unknown_value(monkeypatch, valid_env):
    monkeypatch.setenv("MARKET_DATA_SOURCE", "sim")
    with pytest.raises(ValueError, match="live, simulated, replay"):
        SettingsV2.from_env()


@pytest.mark.parametrize("legacy,expected", [("True", "simulated"), ("false", "live")])
def test_legacy_simulation_mode_maps_with_deprecation_warning(monkeypatch, caplog, valid_env, legacy, expected):
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(market_data_service, "_simulation_mode_warned", False, raising=False)
    monkeypatch.delenv("MARKET_DATA_SOURCE", raising=False)
    monkeypatch.setenv("SIMULATION_MODE", legacy)
    assert SettingsV2.from_env().market_data_source == expected
    assert "deprecated" in caplog.text and "MARKET_DATA_SOURCE" in caplog.text


def test_market_data_source_wins_over_legacy(monkeypatch, valid_env):
    monkeypatch.setenv("SIMULATION_MODE", "True")
    monkeypatch.setenv("MARKET_DATA_SOURCE", "live")
    assert SettingsV2.from_env().market_data_source == "live"


def test_simulation_mode_deprecation_is_logged_once_per_process(monkeypatch, caplog):
    """M1.5b task 16: the warning is logged once, not on every resolve."""
    caplog.set_level(logging.WARNING)
    monkeypatch.setattr(market_data_service, "_simulation_mode_warned", False, raising=False)
    for _ in range(3):
        assert resolve_market_data_source({"SIMULATION_MODE": "true"}) == "simulated"
    assert sum("SIMULATION_MODE is deprecated" in record.getMessage() for record in caplog.records) == 1


NUMERIC_SETTINGS = [
    "MARKET_DATA_TIMEOUT_SECONDS",
    "SIM_SPREAD_BPS",
    "PAPER_EXTRA_SLIPPAGE_BPS",
    "PAPER_FALLBACK_SPREAD_BPS",
    "LIVE_ORDER_TIMEOUT_SECONDS",
    "RISK_METRICS_RETENTION_DAYS",
    "ACCESS_TOKEN_MINUTES",
    "REFRESH_TOKEN_DAYS",
    "LIVE_MAX_DAILY_LOSS_USD",
    "LIVE_MAX_DAILY_NOTIONAL_USD",
    "LIVE_MAX_OPEN_EXPOSURE_USD",
    "LIVE_MAX_ORDERS_PER_DAY",
    "LIVE_MAX_OPEN_ORDERS",
]


@pytest.fixture
def clean_numeric_env(monkeypatch, valid_env):
    for name in NUMERIC_SETTINGS:
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    "name,value",
    [
        ("SIM_SPREAD_BPS", "abc"),
        ("SIM_SPREAD_BPS", "-1"),
        ("SIM_SPREAD_BPS", "101"),
        ("MARKET_DATA_TIMEOUT_SECONDS", "0"),
        ("MARKET_DATA_TIMEOUT_SECONDS", "121"),
        ("MARKET_DATA_TIMEOUT_SECONDS", "ten"),
        ("PAPER_EXTRA_SLIPPAGE_BPS", "101"),
        ("PAPER_EXTRA_SLIPPAGE_BPS", "abc"),
        ("PAPER_FALLBACK_SPREAD_BPS", "nan"),
        ("PAPER_FALLBACK_SPREAD_BPS", "101"),
        ("LIVE_ORDER_TIMEOUT_SECONDS", "0"),
        ("LIVE_ORDER_TIMEOUT_SECONDS", "61"),
        ("LIVE_ORDER_TIMEOUT_SECONDS", "60"),
        ("LIVE_ORDER_TIMEOUT_SECONDS", "31"),
        ("LIVE_ORDER_TIMEOUT_SECONDS", "inf"),
        ("RISK_METRICS_RETENTION_DAYS", "0"),
        ("RISK_METRICS_RETENTION_DAYS", "3651"),
        ("RISK_METRICS_RETENTION_DAYS", "abc"),
        ("ACCESS_TOKEN_MINUTES", "4"),
        ("ACCESS_TOKEN_MINUTES", "61"),
        ("ACCESS_TOKEN_MINUTES", "abc"),
        ("REFRESH_TOKEN_DAYS", "0"),
        ("REFRESH_TOKEN_DAYS", "31"),
        ("LIVE_MAX_DAILY_LOSS_USD", "0"),
        ("LIVE_MAX_DAILY_LOSS_USD", "10001"),
        ("LIVE_MAX_DAILY_NOTIONAL_USD", "0.5"),
        ("LIVE_MAX_DAILY_NOTIONAL_USD", "100001"),
        ("LIVE_MAX_OPEN_EXPOSURE_USD", "0.5"),
        ("LIVE_MAX_OPEN_EXPOSURE_USD", "nan"),
        ("LIVE_MAX_ORDERS_PER_DAY", "0"),
        ("LIVE_MAX_ORDERS_PER_DAY", "1001"),
        ("LIVE_MAX_ORDERS_PER_DAY", "2.5"),
        ("LIVE_MAX_OPEN_ORDERS", "0"),
        ("LIVE_MAX_OPEN_ORDERS", "21"),
    ],
)
def test_malformed_or_out_of_range_numeric_setting_fails_load_naming_it(monkeypatch, clean_numeric_env, name, value):
    """M1.5b task 16: a bad value fails settings load with the variable named, instead of a silent default."""
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        SettingsV2.from_env()


@pytest.mark.parametrize(
    "name,low,high",
    [
        ("MARKET_DATA_TIMEOUT_SECONDS", "1", "120"),
        ("SIM_SPREAD_BPS", "0", "100"),
        ("PAPER_EXTRA_SLIPPAGE_BPS", "0", "100"),
        ("PAPER_FALLBACK_SPREAD_BPS", "0", "100"),
        ("LIVE_ORDER_TIMEOUT_SECONDS", "1", "30"),
        ("RISK_METRICS_RETENTION_DAYS", "1", "3650"),
        ("ACCESS_TOKEN_MINUTES", "5", "60"),
        ("REFRESH_TOKEN_DAYS", "1", "30"),
        ("LIVE_MAX_DAILY_LOSS_USD", "0.01", "10000"),
        ("LIVE_MAX_DAILY_NOTIONAL_USD", "1", "100000"),
        ("LIVE_MAX_OPEN_EXPOSURE_USD", "1", "100000"),
        ("LIVE_MAX_ORDERS_PER_DAY", "1", "1000"),
        ("LIVE_MAX_OPEN_ORDERS", "1", "20"),
    ],
)
def test_numeric_settings_accept_their_bounds(monkeypatch, clean_numeric_env, name, low, high):
    for value in (low, high, ""):
        monkeypatch.setenv(name, value)
        SettingsV2.from_env()


def test_market_data_service_reads_validated_timeout_and_spread(monkeypatch, clean_numeric_env):
    """M1.5b task 16: the market data service takes its defaults from the validated values."""
    monkeypatch.setenv("MARKET_DATA_TIMEOUT_SECONDS", "500")
    with pytest.raises(ValueError, match="MARKET_DATA_TIMEOUT_SECONDS"):
        MarketDataService(source="simulated")
    monkeypatch.setenv("MARKET_DATA_TIMEOUT_SECONDS", "30")
    service = MarketDataService(source="simulated")
    assert service.timeout_seconds == 30.0
    monkeypatch.setenv("SIM_SPREAD_BPS", "abc")
    with pytest.raises(ValueError, match="SIM_SPREAD_BPS"):
        service._simulate_price_data("BTC-USD")


@pytest.mark.parametrize("name", ["PAPER_EXTRA_SLIPPAGE_BPS", "PAPER_FALLBACK_SPREAD_BPS"])
def test_paper_adapter_rejects_a_bad_spread_setting_instead_of_defaulting(monkeypatch, clean_numeric_env, name):
    """M1.5b task 16: the paper adapter takes its defaults from the validated values."""
    monkeypatch.setenv(name, "abc")
    with pytest.raises(ValueError, match=name):
        PaperExecutionAdapterV2.from_env()


def test_jwt_expire_hours_is_deprecated_and_ignored(monkeypatch, clean_numeric_env, caplog):
    from services import settings_v2

    monkeypatch.setattr(settings_v2, "_jwt_expire_hours_warned", False)
    monkeypatch.setenv("JWT_EXPIRE_HOURS", "99999")
    with caplog.at_level("WARNING"):
        settings = SettingsV2.from_env()
        SettingsV2.from_env()
    assert settings.access_token_minutes == 15
    warnings = [r for r in caplog.records if "JWT_EXPIRE_HOURS" in r.getMessage()]
    assert len(warnings) == 1 and "ACCESS_TOKEN_MINUTES" in warnings[0].getMessage()


def test_live_order_timeout_stays_well_under_the_limits_lock_ttl(monkeypatch, clean_numeric_env):
    """Task 7 carry-over 5: the live_limits lock (60 s TTL) is held across the order request and its booking, so the
    request timeout is capped at half the TTL: settings load refuses more, and the adapter never waits longer."""
    from services.coinbase_live_execution_adapter_v2 import CoinbaseLiveExecutionAdapterV2
    from services.env_numbers_v2 import NUMERIC_SETTINGS
    from services.live_limits_v2 import LIMITS_LOCK_TTL_SECONDS

    cap = NUMERIC_SETTINGS["LIVE_ORDER_TIMEOUT_SECONDS"].maximum
    assert cap * 2 <= LIMITS_LOCK_TTL_SECONDS
    assert [getattr(item, "le", None) for item in SettingsV2.model_fields["live_order_timeout_seconds"].metadata if hasattr(item, "le")] == [cap]
    monkeypatch.setenv("LIVE_ORDER_TIMEOUT_SECONDS", "45")
    with pytest.raises(ValueError, match="LIVE_ORDER_TIMEOUT_SECONDS"):
        SettingsV2.from_env()
    # The adapter reads the variable at send time; a value past the cap set after startup is clamped to it.
    assert CoinbaseLiveExecutionAdapterV2.live_order_timeout_seconds() == cap
    monkeypatch.setenv("LIVE_ORDER_TIMEOUT_SECONDS", "3600")
    assert CoinbaseLiveExecutionAdapterV2.live_order_timeout_seconds() == cap
