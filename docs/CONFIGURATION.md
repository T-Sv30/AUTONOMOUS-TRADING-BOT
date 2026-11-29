# Configuration and Redacted Settings Report

> This is for educational/backtesting/paper-trading use only. Live trading involves substantial risk of loss. Not financial advice.

The backend now centralizes runtime configuration in `services/settings_v2.py`.

## Goals

- Validate unsafe production settings at startup.
- Keep compatibility with existing `runtime_config.py` imports.
- Expose a redacted diagnostics report through readiness responses.
- Prevent raw secrets from appearing in readiness payloads or logs.

## Typed settings

`SettingsV2` reads and validates:

- runtime role
- trading mode
- simulation mode
- MongoDB connection config
- CORS origins
- JWT secret strength
- session lengths (see below)
- ops admin allowlist
- Coinbase readonly/live credentials
- manual live-trading gates
- live-order kill switch

## Sessions

- `ACCESS_TOKEN_MINUTES` (default 15, allowed 5-60): lifetime of the bearer access token.
- `REFRESH_TOKEN_DAYS` (default 14, allowed 1-30): lifetime of the rotating refresh token. It lives in the `refresh_token` cookie (HttpOnly, SameSite=Strict, Path=/api/auth, Secure unless `DEBUG`). `POST /api/auth/refresh` rotates it; presenting an already-used token revokes every session of that user.
- `JWT_EXPIRE_HOURS` is removed. If it is still set, one deprecation warning is logged and the value is ignored.

## Redacted report

`SettingsV2.redacted_report()` reports whether secrets are configured and their lengths, but never returns raw values.

Example shape:

```json
{
  "debug": false,
  "trading_mode": "paper",
  "runtime_role": "api",
  "jwt_secret": {"configured": true, "length": 48, "redacted": "***"},
  "coinbase": {
    "api_key": {"configured": false, "length": 0, "redacted": ""}
  },
  "live_trading": {
    "enabled": false,
    "coinbase_live_order_kill_switch": true
  }
}
```

## Readiness

`/readyz` and `/api/ops/readiness` now include the redacted settings report inside the environment block.

Use strict readiness before production deploys:

```bash
curl http://localhost:8000/readyz?strict=true
```

## Environment variable compatibility

Coinbase variables must use the names consumed by the adapter:

```bash
COINBASE_EXCHANGE_API_KEY=
COINBASE_EXCHANGE_API_SECRET=
COINBASE_EXCHANGE_PASSPHRASE=
```

The older shorthand names are not used by the current adapter.

## Production-safe defaults

For API-only production role:

```bash
DEBUG=False
RUNTIME_ROLE=api
API_EMBED_BOT_MANAGER=false
RUN_MONGO_INDEX_BOOTSTRAP=false
TRADING_MODE=paper
MARKET_DATA_SOURCE=live
COINBASE_LIVE_ORDER_KILL_SWITCH=True
```

For worker role:

```bash
RUNTIME_ROLE=worker
RUN_MONGO_INDEX_BOOTSTRAP=false
TRADING_MODE=paper
MARKET_DATA_SOURCE=live
```

## Credential vault

Member exchange API keys are stored envelope-encrypted (a per-record Fernet key wrapped with RSA-OAEP). Generate a 3072-bit key pair from `backend/` with `python -m scripts.generate_credential_keys`; it prints two lines.

| Variable | Set on | Purpose |
| --- | --- | --- |
| `CREDENTIALS_PUBLIC_KEY_B64` | API and worker | Base64 of the PEM public key. Lets a process seal a key but never open one. |
| `CREDENTIALS_PRIVATE_KEY_B64` | Worker only | Base64 of the PEM private key. For the worker (or the combined `all` process) only. Settings validation fails when `DEBUG=False`, this is set and `RUNTIME_ROLE` is anything other than `worker` or `all`. |

Both default to empty. Keep the private key in a secret manager and never log it.

`MARKET_DATA_SOURCE` accepts `live` (real Coinbase prices, default), `simulated` (deterministic fake prices for tests and CI) or `replay`. The older `SIMULATION_MODE` is deprecated; when only it is set, `True` maps to `simulated` and anything else to `live`, with a warning.

`replay` serves the newest stored candles for `MARKET_DATA_REPLAY_EXCHANGE` and does not step through time yet (planned for M4).

`MARKET_DATA_TIMEOUT_SECONDS` (default `10`) is how long a market data request may take before it fails. `SIM_SPREAD_BPS` (default `2`) is the bid/ask spread, in basis points, that the `simulated` source quotes. `PAPER_EXTRA_SLIPPAGE_BPS` (default `0`) adds slippage to paper fills on top of pricing at the bid and ask; it replaces the removed `PAPER_BUY_SLIPPAGE_BPS` and `PAPER_SELL_SLIPPAGE_BPS`. `PAPER_FALLBACK_SPREAD_BPS` (default `2`) is the spread paper fills assume when a quote carries no bid and ask.

`MARKET_DATA_REPLAY_EXCHANGE` (default `coinbase_exchange`) picks which stored candles `replay` reads, since simulated and exchange candles can share one collection. Use `simulation` to replay candles stored by the simulated source.
