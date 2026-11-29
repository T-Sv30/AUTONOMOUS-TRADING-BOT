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
- ops admin allowlist (`OPS_ADMIN_EMAILS`) and the development ops bypass (`OPS_ADMIN_ENABLED`)
- credential vault keys
- Coinbase readonly/live credentials
- manual live-trading gates
- live-order kill switch

## Roles, invites and admins

Every account has one or more roles. Roles are read from the database on every request, so a change applies at once.

| Role | What it can do |
| --- | --- |
| `member` | The default. Paper trading, its own bot, risk settings, exchange keys and alerts, live-preview reads, readiness, and halting its own live orders. Accounts stored before M2 with the old `user` role read as `member`. |
| `trader` | A member who also holds `trading:live-execute`. Until per-member exchange routing (M3), every `/api/live-readonly/*`, `/api/live-trading/*` and `/api/live-approvals*` route uses the operator's own Coinbase key and is **admin-only**, so a trader cannot place live orders over HTTP yet. |
| `admin` | Everything: invites, member suspension and reinstatement, role changes, the admin audit log (`GET /api/admin/audit`), the operator-key live routes, the global emergency halt and releasing any halt. |

- **Signup is invite-only.** An admin creates a single-use invite with `POST /api/admin/invites` (optionally bound to one email, 1-30 days, default 7). The code is shown once; only its SHA-256 hash is stored. Creating and revoking invites is written to `admin_audit` (the code never is). A bad, used, expired or revoked code gets the generic `400 "Could not create account"`. Signup also needs `accept_terms`.
- **First admin.** On a fresh database (no users yet) the first signup **without** an invite code becomes `admin`. When `OPS_ADMIN_EMAILS` is set, only those emails may use this path. In the UI, leave the invite code blank.
- `OPS_ADMIN_EMAILS` (comma-separated, case-insensitive): who gets the `admin` role. A listed email gets it at signup and again at **every login**, so removing `admin` from a listed account through the role route does not last: remove the email from the list too.
- `OPS_ADMIN_ENABLED` (default `False`) only matters when `DEBUG=True`. With `DEBUG=True` and `OPS_ADMIN_ENABLED=False` (the `.env.example` defaults), the ops routes `POST /api/ops/indexes/ensure` and `POST /api/ops/workers/stale-alerts` let every signed-in user through, as a local development convenience. Set `OPS_ADMIN_ENABLED=True` to require the admin role in development too. With `DEBUG=False` the admin role always decides and this variable has no effect. The emergency halt routes never use the development bypass: only an admin may create a global halt or release a global halt, another member's halt or a halt an admin placed (such as the `account_suspended` halt). A member may release only user halts on its own account that it created itself.
- **Suspension** (`POST /api/admin/members/{id}/suspend`) revokes every access and refresh token of the member, stops its bot and places an `account_suspended` user halt. Reinstating does not release that halt; an admin releases it with `POST /api/ops/emergency-halt/release` and `{"scope": "user", "user_id": "<id>"}`.

## Sessions

- `ACCESS_TOKEN_MINUTES` (default 15, allowed 5-60): lifetime of the bearer access token. The frontend keeps it in memory only, never in `localStorage`.
- `REFRESH_TOKEN_DAYS` (default 14, allowed 1-30): lifetime of the rotating refresh token. It lives in the `refresh_token` cookie (HttpOnly, SameSite=Strict, Path=/api/auth, Secure unless `DEBUG`). `POST /api/auth/refresh` rotates it; presenting an already-used token revokes every session of that user.
- **Sessions slide.** Every refresh issues a new cookie valid for `REFRESH_TOKEN_DAYS` from that moment, so a session ends only after 14 days (by default) without use, on logout, on `POST /api/auth/logout-all`, on suspension or on refresh-token reuse. There is no absolute session limit yet.
- **The frontend and the API must be on the same site** (the same registrable domain, for example `app.example.com` and `api.example.com`, or one host). The refresh cookie is `SameSite=Strict`, so a browser does not send it cross-site: if the two are on different sites, every page reload and every access-token expiry signs the user out.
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

## Live limits

Every non-dry-run live order passes the per-order checks (`LIVE_MAX_ORDER_NOTIONAL_USD`, symbol allowlist) and then the cumulative live limits. The operator sets each cap; a member may store a lower value through `POST /api/bot-config` (`live_max_daily_loss_usd`, `live_max_daily_notional_usd`, `live_max_open_exposure_usd`, `live_max_orders_per_day`, `live_max_open_orders`). A value above the cap is refused with 400, and a stored value above the cap is clamped to it.

| Variable | Type | Default | Range | Limit |
| --- | --- | --- | --- | --- |
| `LIVE_MAX_DAILY_LOSS_USD` | float | 10 | 0.01–10000 | Live book loss since 00:00 UTC: realized P&L of today's fills, today's quote-currency buy fees, and the unrealized P&L of open live positions marked at the exchange's bid. Reaching it refuses orders. |
| `LIVE_MAX_DAILY_NOTIONAL_USD` | float | 50 | 1–100000 | Today's filled notional, plus open orders that may still fill, plus the new order. |
| `LIVE_MAX_OPEN_EXPOSURE_USD` | float | 50 | 1–100000 | Cost basis of open live positions, plus pending buys, plus the new buy. Sells do not add to it. |
| `LIVE_MAX_ORDERS_PER_DAY` | int | 20 | 1–1000 | Live orders created since 00:00 UTC, whatever their outcome. Dry-run previews do not count. |
| `LIVE_MAX_OPEN_ORDERS` | int | 1 | 1–20 | Live orders not in a terminal state, `submit_unknown` included. |

A daily loss breach also halts the member's live orders until the next 00:00 UTC (an admin may release the halt earlier). Any breach writes a `live_limit_breached` audit row and alert. If the limits cannot be computed (a database error, no usable bid for an open position, or a filled live order missing from the live ledger), the order is refused with `usage_unavailable`. Orders of one member are limit-checked one at a time under the `live_limits:<user_id>` execution lock, held until the order is submitted or fails and expiring after 60 seconds.

## Credential vault

Member exchange API keys are stored envelope-encrypted (a per-record Fernet key wrapped with RSA-OAEP). Generate a 3072-bit key pair from `backend/` with `python -m scripts.generate_credential_keys`; it prints two lines.

| Variable | Set on | Purpose |
| --- | --- | --- |
| `CREDENTIALS_PUBLIC_KEY_B64` | API and worker | Base64 of the PEM public key. Lets a process seal a key but never open one. |
| `CREDENTIALS_PRIVATE_KEY_B64` | Worker (or `all`) | Base64 of the PEM private key. For the worker (or the combined `all` process) only. Settings validation fails when `DEBUG=False`, this is set and `RUNTIME_ROLE` is anything other than `worker` or `all`. |

Both default to empty. Keep the private key in a secret manager and never log it. Secret settings are hidden from `repr(SETTINGS)` and from settings validation errors.

**`RUNTIME_ROLE=all` caveat.** The `all` role (the `.env.example` default) runs the API and the worker in one process, so that process holds the private key and the API can open stored keys. The "API seals, only the worker opens" separation exists only when you run split roles: `RUNTIME_ROLE=api` with the public key alone, and `RUNTIME_ROLE=worker` with the private key.

## Secrets from files

Each secret can come from an environment variable or from a file. Set `NAME_FILE` to a path and the settings loader reads the file at startup and uses its contents, with surrounding whitespace removed, as `NAME`. This works for `JWT_SECRET`, `MONGO_URL`, `CREDENTIALS_PUBLIC_KEY_B64`, `CREDENTIALS_PRIVATE_KEY_B64`, `COINBASE_EXCHANGE_API_KEY`, `COINBASE_EXCHANGE_API_SECRET`, `COINBASE_EXCHANGE_PASSPHRASE` and `LIVE_APPROVAL_TOKEN`.

Startup fails when both `NAME` and `NAME_FILE` are set to different values, or when the file is missing or empty. The error names the variable and the path, never the contents.

## Client IPs and rate limits

The login throttle and the rate limiter key on the client's IP. Behind a reverse proxy the socket peer is the proxy, so set `TRUSTED_PROXY_IPS` to the proxy's addresses or CIDR ranges. Only then is `X-Forwarded-For` read, from the right, and the first hop that is not a trusted proxy is the client. With it unset, the header is ignored.

After a deploy, call `GET /api/admin/client-ip` as an admin. `resolved` must be your own public IP. If it shows the proxy's address, add the `peer` value's range to `TRUSTED_PROXY_IPS`.

| Rule | Route | Limit |
| --- | --- | --- |
| `exchange_key_connect` | `POST /api/exchange-keys` | 10 per member per hour |
| `auth_refresh` | `POST /api/auth/refresh` | 120 per IP per 5 minutes |

Login and signup keep their failure throttle: 8 failures per email and IP, or 30 per IP, in 15 minutes. Counts live in the `rate_limits` collection, so all API replicas share them.

`/readyz?strict=true` fails with:
- `rate_limiter` when the middleware is not in the running app.
- `client_ip_resolution` when a request carrying `X-Forwarded-For` arrived from an untrusted peer in the last 15 minutes, which means a proxy is missing from `TRUSTED_PROXY_IPS`. The probe request counts, so run it through the public URL.

## Refresh token reuse

A refresh token presented again within 10 seconds of its use gets 401 and nothing else. That is a second tab or a lost response, so the user's other sessions are kept. Reuse after 10 seconds still revokes every session of the user.

## Indexes

New collections in M2 rely on indexes: unique invite code hash and invite id, unique refresh-token hash, TTL expiry on invites and refresh tokens (`expires_at_ts`), and the partial unique index that allows one active exchange key per member and exchange. They are created only by the index bootstrap (`MongoIndexServiceV2.ensure_indexes`). In production `RUN_MONGO_INDEX_BOOTSTRAP` defaults to `False`, so run the bootstrap once after upgrading: either call `POST /api/ops/indexes/ensure` as an admin (it needs the `ops:indexes` scope, which `admin` has) and read the `errors` in its response, or start the API once with `RUN_MONGO_INDEX_BOOTSTRAP=True` and read the startup log. A failed index is reported there, not raised.

## Upgrading to M2

1. **Generate the vault key pair:** `cd backend && python -m scripts.generate_credential_keys`. It prints the public and private key as two base64 lines.
2. **Place the keys:** `CREDENTIALS_PUBLIC_KEY_B64` on the API (and worker); `CREDENTIALS_PRIVATE_KEY_B64` on the worker only (see the `all` caveat above).
3. **Admins:** set `OPS_ADMIN_EMAILS` to the operator's email(s), deploy, then log in with that account to receive the `admin` role. Existing accounts become active members.
4. **Session settings:** remove `JWT_EXPIRE_HOURS` and set `ACCESS_TOKEN_MINUTES` (and optionally `REFRESH_TOKEN_DAYS`). Put the frontend and the API on the same site (see Sessions).
5. **Indexes:** as an admin, run `POST /api/ops/indexes/ensure` and check that its `errors` list is empty.
6. **Revoke pre-upgrade tokens.** Access tokens issued before the upgrade keep their old expiry (12 hours by default, longer if `JWT_EXPIRE_HOURS` was raised) and stay valid until then. To end them now, bump every user's token version in `mongosh`:

   ```js
   db.users.updateMany({}, {$inc: {token_version: 1}})
   ```

   Everyone then signs in again and gets a short access token plus a refresh cookie.

`MARKET_DATA_SOURCE` accepts `live` (real Coinbase prices, default), `simulated` (deterministic fake prices for tests and CI) or `replay`. The older `SIMULATION_MODE` is deprecated; when only it is set, `True` maps to `simulated` and anything else to `live`, with a warning.

`replay` serves the newest stored candles for `MARKET_DATA_REPLAY_EXCHANGE` and does not step through time yet (planned for M4).

`MARKET_DATA_TIMEOUT_SECONDS` (default `10`) is how long a market data request may take before it fails. `SIM_SPREAD_BPS` (default `2`) is the bid/ask spread, in basis points, that the `simulated` source quotes. `PAPER_EXTRA_SLIPPAGE_BPS` (default `0`) adds slippage to paper fills on top of pricing at the bid and ask; it replaces the removed `PAPER_BUY_SLIPPAGE_BPS` and `PAPER_SELL_SLIPPAGE_BPS`. `PAPER_FALLBACK_SPREAD_BPS` (default `2`) is the spread paper fills assume when a quote carries no bid and ask.

`MARKET_DATA_REPLAY_EXCHANGE` (default `coinbase_exchange`) picks which stored candles `replay` reads, since simulated and exchange candles can share one collection. Use `simulation` to replay candles stored by the simulated source.
