# Deploying on Railway

The owner chose Railway on 2026-11-29. This page records how secrets are placed and what must change before
real money is involved.

## Services

| Railway service | Start command | `RUNTIME_ROLE` | Notes |
| --- | --- | --- | --- |
| api | Dockerfile default (`uvicorn server:app`) | `api` | Public. Health check path `/healthz`. |
| worker | `python worker.py` | `worker` | No public domain. Runs the bots and the credential sweep. |
| indexes | `python manage_indexes.py` | `indexes` | Run once after each upgrade, then stop. |
| frontend | `frontend/` build | | `REACT_APP_BACKEND_URL` is the api's public URL. |
| MongoDB | Railway's MongoDB, or Atlas | | Use a URL with a user and password. |

Keep the frontend and the api on the same site so the refresh cookie, which is SameSite=Strict, is sent.

The worker's clock must be NTP-synced. Coinbase API tokens live only 120 seconds, so a worker clock about two
minutes off makes Coinbase refuse every member's key; the worker's breaker then holds the refusals as
"unavailable" after three suspensions and alerts every admin, but those first suspensions still happen.

## Secrets

Secrets are set as Railway service variables, which Railway injects as environment variables at startup.
Set each one on the services that need it, not as a shared variable.

| Variable | api | worker | indexes |
| --- | --- | --- | --- |
| `JWT_SECRET` | yes | yes | |
| `MONGO_URL` | yes | yes | yes |
| `CREDENTIALS_PUBLIC_KEY_B64` | yes | yes | |
| `CREDENTIALS_PRIVATE_KEY_B64` | **never** | yes | |
| `TRUSTED_PROXY_IPS` | yes | | |
| `COINBASE_LIVE_ORDER_KILL_SWITCH` | `true` | `true` | `true` |

- The api refuses to start with the private key set.
- If a variable is missing at startup, the process fails to start instead of running half-configured. Railway keeps the previous deployment serving.
- Every secret also accepts `NAME_FILE` (see "Secrets from files" in CONFIGURATION.md). Railway has no file-mounted secrets today, so this is for a later move to KMS or another host.

## Trusted proxy

Railway's edge proxy forwards every request, so the api's socket peer is the proxy. After the first deploy:

1. Leave `TRUSTED_PROXY_IPS` empty and call `GET /api/admin/client-ip` as the admin through the public URL.
2. Put the `peer` value's range into `TRUSTED_PROXY_IPS` and redeploy.
3. Call it again. `resolved` must now be your own public IP, and `/readyz?strict=true` must not list `client_ip_resolution`.

Until this is done, every user shares one login throttle bucket.

## Launch blocker: move the vault private key to KMS

**Do this before the first member trades with real money.** The owner deferred it on 2026-11-29. Until then
the worker holds `CREDENTIALS_PRIVATE_KEY_B64` as a Railway variable. Anyone with access to the Railway
project, or to the worker's memory, can open every stored exchange key.

The plan:
1. Create an AWS KMS asymmetric key, `RSA_3072`, for `ENCRYPT_DECRYPT`.
2. Export its public key and set it as `CREDENTIALS_PUBLIC_KEY_B64` on the api.
3. Change the worker to unwrap each record's data key with KMS `Decrypt` using `RSAES_OAEP_SHA_256`, instead of the local private key. Prove it first with a round-trip test against the current vault format.
4. Re-seal the keys members already stored. Each record's `key_id` tells which key sealed it, so the worker can hold both keys while it re-seals.
5. Remove `CREDENTIALS_PRIVATE_KEY_B64` from Railway.

If KMS is unreachable, member live trading pauses and paper trading continues. This step is also listed
as a gate in the M3 plan.
