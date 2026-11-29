# Milestone 2: Accounts and Keys Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the app invite-only, with admin and member roles, revocable sessions, and per-member exchange keys that are stored sealed. Keys that can withdraw are rejected, and tests prove no member can read another member's data.

**Architecture:**
- Roles live on the user document. The first user, or a user named in `OPS_ADMIN_EMAILS`, becomes admin. Admins manage invites, suspensions and roles through `/api/admin/*`, and every admin action is written to an admin audit log.
- Exchange keys use envelope encryption. Each record gets its own Fernet data key, which is wrapped with an RSA-OAEP public key. The API holds only the public key, so it can seal but never open. Only the worker holds the private key, and it opens records in M3.
- On connect, the API asks the exchange what the key may do. Coinbase Advanced Trade uses `GET /api/v3/brokerage/key_permissions`. Kraken uses `POST /0/private/GetApiKeyInfo`. The plaintext lives only for that request.
- Access tokens last 15 minutes. Rotating refresh tokens live in an httpOnly cookie, and reuse of an old one revokes the whole session family.

**Tech Stack:** Python 3.12, FastAPI, Motor/MongoDB, aiohttp, PyJWT (ES256 for Coinbase), `cryptography==50.0.2` (new pin), pytest with pytest-asyncio. React 19 with axios, tested with craco/jest.

**Spec:** `docs/superpowers/specs/2026-11-24-premium-upgrade-design.md`, section "Milestone 2: Accounts and keys". It also draws on the roadmap rows marked M2 in "Full-Potential Roadmap (1)" (Nov 25, 2026): key-permission endpoints, admin tools for roles, keys decrypted only where used, and per-user limits with history. M1.5b owner decision 1 moved refresh tokens and httpOnly cookies here.

**Status:** Draft for owner review. Approve or change the "Decisions for the owner" section before execution.

## Process

M1.5a and M1.5b used CI to prove each test fails first. M2 keeps test-first, but most of M2 is new code, so its red runs would only show import errors.

1. **Changed behavior gets a red run.** Tasks 2, 3, 8 and 9 change what existing endpoints do. Push their tests alone and confirm CI fails on behavior. The fix commit ends with `Failing first: <run URL>`. Never push the fix while the test-only run is in progress.
2. **New code lands with its tests.** Tasks 1, 4–7 and 10–12 may commit tests and code together. CI must be green.
3. **Batches and review.** A reviewer checks each batch. A final whole-branch review and one fix pass follow. Do not merge.
   - Batch A: Tasks 1–3 (roles, invites, suspension).
   - Batch B: Tasks 4–8 (keys).
   - Batch C: Tasks 9–10 (sessions).
   - Batch D: Tasks 11–12 (limits history, isolation suite), then Task 13.

## Global Constraints

- **Branch:** `feat/m2-accounts-keys`, cut from `main` at e839a45. One PR. The owner merges.
- **Safety only gets stricter.** Nothing may weaken the kill switch, the live gate, approval challenges, halts or the paper-to-live stages.
- **No live exchange calls in tests or CI.** Permission checkers take an injected session. Tests use recorded responses.
- **Exchange secrets never reach Mongo, logs or responses in plain text.** Responses show only the last four characters of the API key, never any part of the secret.
- **Withdrawal-capable keys are rejected.** A failed or unclear permission check also rejects the key.
- **Live autonomous trading stays off for everyone.** M2 adds no path that enables it.
- **Existing deployments keep working.** Existing users become active members. Indexes follow the M1.5b rule: a failed index is reported in `ensure_indexes`, never raised.
- **Generic auth errors.** Signup failures still return `400 "Could not create account"`. That includes a bad, used, expired or revoked invite.
- **CI is the source of truth.** It runs Python 3.12. The phone cannot run the backend suite.
- **Dependencies:** add `cryptography==50.0.2` to `backend/requirements.txt`. Add no other backend dependency. ccxt arrives in M3.
- **Frontend scope:** only the login and signup flow changes. The admin, keys and settings screens are spec M7.

## Review Focus

1. **Fresh deployment, nobody has signed up yet, and `OPS_ADMIN_EMAILS` is unset.** The first signup without an invite becomes admin. Two concurrent first signups must produce exactly one admin and one 400. Test in Task 1.
2. **A member pastes a Coinbase key whose permission check times out or returns 500.** The key is rejected with a 400 saying the check failed. Nothing is stored, and the secret is not logged. Test in Task 7.
3. **An admin suspends a member who has a running bot and an open browser session.** The bot stops within one manager cycle, the next API call returns 403, and a refresh returns 401. Test in Task 3.
4. **A stolen refresh cookie is used after its owner already refreshed.** The reuse revokes every session of that user, the attacker's request and the owner's next one. Test in Task 9.
5. **A member calls a live read-only route.** That route reads the operator's global Coinbase key, so it returns 403 unless the caller is admin. Test in Task 8.

## Decisions for the owner

These are the plan's own calls where the spec or roadmap leaves room. Approve or change them before execution.

1. **Envelope encryption instead of one shared Fernet key.** The spec says Fernet with a master key from env. The roadmap adds that only the worker should be able to decrypt. This plan keeps Fernet for the data and wraps each record's Fernet key with an RSA-OAEP-3072 public key. The API gets `CREDENTIALS_PUBLIC_KEY_B64` only. The worker gets `CREDENTIALS_PRIVATE_KEY_B64`. Startup fails if an API-only process has the private key. The simpler alternative is one `CREDENTIALS_FERNET_KEY` in both processes.
2. **Live routes become admin-only until M3.** `/api/live-readonly/*`, `/api/live-trading/*` and `/api/live-approvals/*` all use the operator's global `COINBASE_EXCHANGE_*` key. Once members exist, any member could read or trade the operator's account through them. M3 moves them to per-user keys through the ccxt adapter.
3. **Roles map onto the existing ones.** The spec's `member` is a new `member` role, and stored `user` roles read as `member`. The existing `trader` role stays as an extra an admin can grant, and it still unlocks `trading:live-execute`. The admin role replaces the `OPS_ADMIN_EMAILS` check in `is_ops_admin`. The env list now names who gets the admin role at signup or login.
4. **Session lengths.** Access tokens last 15 minutes, from the roadmap. Refresh tokens last 14 days and rotate on every use. They are held in the cookie `refresh_token` with HttpOnly, SameSite=Strict, Path=/api/auth, and Secure unless `DEBUG`. The frontend keeps the access token in memory only. `JWT_EXPIRE_HOURS` is replaced by `ACCESS_TOKEN_MINUTES` (5–60, default 15) and `REFRESH_TOKEN_DAYS` (1–30, default 14).
5. **Member terms at invite acceptance.** This is a roadmap item outside the spec. Signup requires `accept_terms: true`, and the user record stores `terms_version` and `terms_accepted_at`. The plan ships `docs/MEMBER_TERMS.md` as version `2026-11-28`, drafted from the roadmap sentence: their keys, their money, their decisions, software provided as is. The owner should edit the wording before merge.
6. **Invites.** Codes look like `inv_` plus 32 URL-safe random characters, and only their SHA-256 hash is stored. They expire after 7 days by default, and an admin may choose 1 to 30. An invite may optionally be bound to one email.
7. **Keys without trade permission are accepted.** A view-only key is stored with `can_trade: false`, so it can be used for read-only views. M3 refuses to place orders with it.

---

### Task 1: Roles and admin bootstrap

**Files:**
- Modify: `backend/services/authorization_v2.py` (`Role`, `ROLE_SCOPES`, `normalize_roles`, `public_user`)
- Modify: `backend/auth_core.py` (`signup`, `login`)
- Modify: `backend/api_routes_v3.py:119-130` (`is_ops_admin`)
- Create: `backend/services/admin_bootstrap_v2.py`
- Test: `backend/tests/test_roles_and_bootstrap.py`

**Interfaces:**
- Produces: `Role.MEMBER = "member"`. `normalize_roles` maps a stored `"user"` and an empty list to `{"member"}`. `ROLE_SCOPES["member"]` equals today's `DEFAULT_USER_SCOPES`. `Role.USER` stays as an alias so old documents keep working.
- Produces: `is_admin(user: dict) -> bool`, which is true when `"admin"` is in `normalize_roles(user)`. `is_ops_admin` keeps its `DEBUG and not OPS_ADMIN_ENABLED` test bypass and otherwise returns `is_admin(user)`.
- Produces: `AdminBootstrapV2(db, admin_emails: set[str])` in `admin_bootstrap_v2.py`.
  - `async def may_sign_up_without_invite(email: str) -> bool` is true only while `db.users` is empty. When `admin_emails` is non-empty, the email must also be in it.
  - `async def claim_first_admin(user_id: str) -> bool` inserts `{"_id": "admin_bootstrap", "user_id": ..., "at": ...}` into `system_flags`. A `DuplicateKeyError` returns False.
  - `async def apply_env_admin(user: dict) -> dict` adds `"admin"` to `roles` with `$addToSet` when the email is in `admin_emails`, and returns the updated user.
- Signup and login call `apply_env_admin`. `public_user` is returned as `user` in `TokenResponse`, so it now includes roles.

- [ ] **Step 1: Write the tests.**
  - `test_stored_user_role_reads_as_member`: `normalize_roles({"roles": ["user"]}) == {"member"}`, and `effective_scopes` is unchanged from today.
  - `test_first_signup_without_invite_becomes_admin`: on an empty FakeDB, `may_sign_up_without_invite` is True, `claim_first_admin` succeeds, and the stored user has roles `["admin"]`.
  - `test_two_concurrent_first_signups_make_one_admin`: `asyncio.gather` two `claim_first_admin` calls, and exactly one returns True.
  - `test_env_admin_list_restricts_bootstrap`: with `admin_emails={"owner@x.io"}`, `may_sign_up_without_invite("other@x.io")` is False even on an empty database.
  - `test_env_named_user_gets_admin_on_login`: an existing member whose email is in the list has `"admin"` added after `apply_env_admin`.
  - `test_is_ops_admin_follows_the_role`: with `DEBUG` off and `OPS_ADMIN_ENABLED` on, a member is not ops admin and an admin is.
- [ ] **Step 2:** Implement, push, confirm green and commit `feat: admin and member roles with first-user bootstrap (M2 task 1)`.

### Task 2: Invite-only signup with terms

**Files:**
- Create: `backend/services/invite_service_v2.py`
- Create: `backend/api_admin_routes_v2.py` (router with prefix `/api/admin`, included in `app_factory.py`)
- Create: `docs/MEMBER_TERMS.md`
- Modify: `backend/auth_core.py` (`UserCreate`, `signup`)
- Modify: `backend/services/mongo_indexes_v2.py`
- Create: `backend/tests/auth_helpers.py`, and use it in the 7 test files that call `/api/auth/signup`: `test_live_order_state_and_safety_v2.py`, `test_live_approval_challenges_v2.py`, `test_request_errors_v2.py`, `test_scope_enforcement_middleware_v2.py`, `test_e2e_paper_smoke.py`, `test_auth_hardening.py`, `test_bot_config_validation.py`
- Test: `backend/tests/test_invites.py`

**Interfaces:**
- Produces: `TERMS_VERSION = "2026-11-28"` in `invite_service_v2.py`.
- Produces: `InviteServiceV2(db)`.
  - `async def create(created_by: str, expires_in_days: int = 7, email: str | None = None) -> tuple[str, dict]` returns the plaintext code once, plus the stored document. That document holds `id`, `code_hash`, `email`, `created_by`, `created_at`, `expires_at` as a BSON date, `used_at=None`, `used_by=None` and `revoked=False`.
  - `async def claim(code: str, email: str) -> dict | None` is one `find_one_and_update`. It matches the hash, `used_at: None`, `revoked: False`, `expires_at > now`, and `email` either null or equal. It sets `used_at`.
  - `async def release(invite_id: str) -> None` resets `used_at`. It runs when user creation fails after the claim.
  - `async def revoke(invite_id: str) -> bool` and `async def list(limit: int) -> list[dict]`. List results never include `code_hash`.
- Produces: `UserCreate` gains `invite_code: str | None = None` and `accept_terms: bool = False`.
- Signup order:
  1. Throttle.
  2. If `accept_terms` is not true, return 400.
  3. If `may_sign_up_without_invite`, call `claim_first_admin`. If that claim loses, return 400. Otherwise `claim` the invite, or return 400.
  4. Insert the user with `status: "active"`, `invited_by`, `terms_version` and `terms_accepted_at`. On `DuplicateKeyError`, `release` the invite and return 400.
  - Every failure returns `400 "Could not create account"` and records an auth failure.
- Produces routes, all requiring `is_admin`:
  - `POST /api/admin/invites` takes `{expires_in_days: 1–30, email?}` and returns `{code, invite}`.
  - `GET /api/admin/invites?limit=` with a limit of 1 to 500.
  - `POST /api/admin/invites/{invite_id}/revoke`.
- Indexes: unique `code_hash` and `expires_at_ts` TTL on `invites`, and unique `_id` on `system_flags`. The `_id` index is implicit.
- Produces `auth_helpers.signup_member(client, email, password) -> dict`. It inserts an invite through `InviteServiceV2` directly and signs up with it and `accept_terms: true`.

- [ ] **Step 1: Write the failing tests.**
  - `test_signup_without_invite_is_refused_once_users_exist`: 400 with detail `"Could not create account"`.
  - `test_invite_is_single_use`: the first signup gets 200 and a second email with the same code gets 400.
  - `test_expired_and_revoked_invites_are_refused`.
  - `test_invite_bound_to_email_refuses_other_emails`.
  - `test_failed_user_insert_releases_the_invite`: a duplicate email returns 400 and the invite's `used_at` is None afterwards.
  - `test_terms_must_be_accepted`: `accept_terms` false returns 400. On success the user stores `terms_version == "2026-11-28"`.
  - `test_member_cannot_create_invites`: 403. `test_invite_list_never_returns_code_hash`.
- [ ] **Step 2:** Push the tests alone and confirm the red. Today signup is open, so the first test gets 200.
- [ ] **Step 3:** Implement, move the 7 test files to `signup_member`, push, confirm green and commit `feat: invite-only signup with member terms (M2 task 2)` with the `Failing first:` line.

### Task 3: Suspension, role grants and the admin audit log

**Files:**
- Create: `backend/services/member_admin_service_v2.py`
- Modify: `backend/api_admin_routes_v2.py`, `backend/auth_core.py` (`get_current_user`, `login`), `backend/services/scope_enforcement_middleware_v2.py` (user loader), `backend/services/bot_manager.py` (active config query)
- Test: `backend/tests/test_member_admin.py`

**Interfaces:**
- Produces: `MemberAdminServiceV2(db)`.
  - `async def suspend(admin: dict, user_id: str, reason: str) -> dict` sets `status: "suspended"` and `suspended_at`, and `$inc`s `token_version`. It revokes all refresh tokens once Task 9 exists. It sets `bot_configs.is_active=False` with `halt_reason="account_suspended"` and writes a user `live_halts` record through `LivePreSubmitSafetyServiceV2.create_halt`. An admin cannot suspend themself or the last active admin. Both return 400.
  - `async def reinstate(admin: dict, user_id: str) -> dict` sets `status: "active"`. It does not release the halt: an admin uses the existing release route.
  - `async def set_roles(admin: dict, user_id: str, add: set[str], remove: set[str]) -> dict` accepts only `member`, `trader` and `admin`. It refuses to remove the last admin.
  - `async def list_members(limit: int) -> list[dict]` returns `public_user` plus `status`, `created_at` and `invited_by`.
  - Every method appends `{id, admin_id, action, target_user_id, details, at}` to `admin_audit`.
- Produces routes, all requiring `is_admin`:
  - `GET /api/admin/members`.
  - `POST /api/admin/members/{user_id}/suspend` taking `{reason}`.
  - `POST /api/admin/members/{user_id}/reinstate`.
  - `POST /api/admin/members/{user_id}/roles` taking `{add: [], remove: []}`.
  - `GET /api/admin/audit?limit=`.
- `get_current_user` and the middleware loader return 403 `"Account suspended"` for `status == "suspended"`. Login returns the generic 401 for a suspended user. `BotManager` selects `{"is_active": True}` configs, then skips any whose user is suspended.

- [ ] **Step 1: Write the failing tests.**
  - `test_suspended_member_gets_403_on_next_call`: a token issued before suspension now gets 403.
  - `test_suspension_stops_bots_and_halts_live_orders`: `is_active` is False, an active user halt exists, and the pre-submit `safe_check` is not allowed.
  - `test_admin_cannot_suspend_self_or_last_admin`.
  - `test_trader_role_grant_unlocks_live_execute_scope`.
  - `test_bot_manager_skips_suspended_users`: a suspended user's config with `is_active: True` is not run.
  - `test_every_admin_action_is_audited`: suspend, reinstate and set_roles each add one `admin_audit` row naming the admin.
  - `test_member_cannot_call_admin_routes`: 403 on each `/api/admin/*` route.
- [ ] **Step 2:** Push the tests alone and confirm the red. Today a suspended status is ignored and the call gets 200.
- [ ] **Step 3:** Implement, push, confirm green and commit `feat: suspend members, grant roles, audit admin actions (M2 task 3)` with the `Failing first:` line.

### Task 4: Credential vault

**Files:**
- Create: `backend/services/credential_vault_v2.py`
- Create: `backend/scripts/generate_credential_keys.py`
- Modify: `backend/services/settings_v2.py` (two fields, plus a validator), `backend/requirements.txt`, `.env.example`, `docs/CONFIGURATION.md`
- Test: `backend/tests/test_credential_vault.py`

**Interfaces:**
- Produces: `SettingsV2.credentials_public_key_b64: str = ""` and `credentials_private_key_b64: str = ""`, read from `CREDENTIALS_PUBLIC_KEY_B64` and `CREDENTIALS_PRIVATE_KEY_B64`. A model validator raises when `runtime_role == "api"`, `debug` is false and the private key is set. The message names `CREDENTIALS_PRIVATE_KEY_B64`.
- Produces: `CredentialSealer(public_key_pem: bytes)` with `seal(secret: dict[str, str]) -> dict`. It returns `{"v": 1, "key_id": <first 16 hex of SHA-256 of the DER public key>, "wrapped_key": <b64>, "token": <Fernet token>}`. It generates `Fernet.generate_key()` per call and wraps it with RSA-OAEP using MGF1-SHA256 and SHA-256.
- Produces: `CredentialOpener(private_key_pem: bytes)` with `open(sealed: dict) -> dict[str, str]`. It raises `CredentialVaultError` on an unknown `v`, a `key_id` mismatch or a bad token.
- Produces: `sealer_from_settings(settings) -> CredentialSealer | None`, which is None when the public key is unset. `opener_from_settings` is the same for the private key. Each decodes base64 PEM.
- `generate_credential_keys.py` prints both env lines for a new 3072-bit key pair. Its docstring says to give the private line to the worker only.

- [ ] **Step 1: Write the tests.**
  - `test_seal_then_open_round_trips`.
  - `test_sealed_record_contains_no_plaintext`: neither the API key nor the secret appears anywhere in `json.dumps(sealed)`.
  - `test_two_seals_of_the_same_secret_differ`.
  - `test_opener_rejects_other_key_pair` raises `CredentialVaultError`.
  - `test_api_process_with_private_key_fails_settings`: the validation error names the variable.
- [ ] **Step 2:** Implement, push, confirm green and commit `feat: envelope-encrypted credential vault (M2 task 4)`.

### Task 5: Coinbase Advanced Trade permission check

**Files:**
- Create: `backend/services/exchange_key_permissions_v2.py` (shared types plus the Coinbase checker)
- Create: `backend/tests/fixtures/coinbase_key_permissions_*.json` (recorded bodies: view-only, trade, transfer)
- Test: `backend/tests/test_coinbase_key_permissions.py`

**Interfaces:**
- Produces: `KeyPermissions` as a frozen dataclass with `can_view: bool`, `can_trade: bool`, `can_withdraw: bool`, `raw: list[str]` and `ip_allowlist: list[str] | None`.
- Produces: `KeyCheckError(Exception)`. Its message never contains the key or the secret.
- Produces: `class CoinbaseAdvancedKeyChecker` with `__init__(self, session_factory=aiohttp.ClientSession, base_url="https://api.coinbase.com", timeout_seconds=10.0)` and `async def check(self, api_key: str, api_secret: str) -> KeyPermissions`.
  - `api_key` is the CDP key name `organizations/{org}/apiKeys/{id}`. `api_secret` is its EC private key PEM. Any other format raises `KeyCheckError("Coinbase keys must be a CDP key name with an EC private key")`.
  - It signs an ES256 JWT with header `kid=api_key` and a random hex `nonce`. The claims are `sub=api_key`, `iss="cdp"`, `nbf=now`, `exp=now+120` and `uri="GET api.coinbase.com/api/v3/brokerage/key_permissions"`. It sends `GET /api/v3/brokerage/key_permissions` with `Authorization: Bearer <jwt>`.
  - It maps `can_transfer` to `can_withdraw`. Any non-200 status, timeout, non-JSON body or missing boolean raises `KeyCheckError`.

- [ ] **Step 1: Write the tests** with a fake session that captures the request and returns a fixture.
  - `test_transfer_key_reports_can_withdraw`.
  - `test_view_only_key_reports_no_trade`.
  - `test_request_is_signed_es256_for_the_permissions_uri`: decode the captured JWT with the test public key and check `uri`, `iss`, `sub` and that `exp - nbf == 120`.
  - `test_timeout_and_500_raise_key_check_error`, and the error text contains no part of the secret.
  - `test_non_ec_secret_is_refused_before_any_request`.
- [ ] **Step 2:** Implement, push, confirm green and commit `feat: Coinbase Advanced Trade key permission check (M2 task 5)`.

### Task 6: Kraken permission check

**Files:**
- Modify: `backend/services/exchange_key_permissions_v2.py`
- Create: `backend/tests/fixtures/kraken_api_key_info_*.json` (with and without withdraw rights)
- Test: `backend/tests/test_kraken_key_permissions.py`

**Interfaces:**
- Consumes: `KeyPermissions`, `KeyCheckError` from Task 5.
- Produces: `KRAKEN_WITHDRAW_PERMISSIONS = frozenset({"withdraw-funds", "add-withdraw-address", "update-withdraw-address"})`.
- Produces: `kraken_sign(url_path: str, nonce: str, postdata: str, secret_b64: str) -> str`. It computes base64 of HMAC-SHA512, keyed by the decoded secret, over `url_path.encode() + sha256((nonce + postdata).encode()).digest()`.
- Produces: `class KrakenKeyChecker` with the same constructor shape, `base_url="https://api.kraken.com"`, and `async def check(self, api_key: str, api_secret: str) -> KeyPermissions`.
  - It sends `POST /0/private/GetApiKeyInfo` with the form body `nonce=<ms>` and the headers `API-Key` and `API-Sign`.
  - It maps `can_view` to `"query-funds"` in permissions, `can_trade` to `"modify-trades"` in permissions, and `can_withdraw` to any overlap with `KRAKEN_WITHDRAW_PERMISSIONS`. It copies `ip_allowlist`.
  - A non-empty `error` array, a non-200 status, a timeout or a malformed `result` raises `KeyCheckError`.

- [ ] **Step 1: Write the tests.**
  - `test_kraken_sign_matches_the_documented_example`: use the vector from Kraken's REST authentication guide. The path is `/0/private/AddOrder`, the nonce `1616492376594`, the postdata `nonce=1616492376594&ordertype=limit&pair=XBTUSD&price=37500&type=buy&volume=1.25`, and the secret `kQH5HW/8p1uGOVjbgWA7FunAmGO8lsSUXNsu3eow76sz84Q18fWxnyRzBHCd3pd5nE9qa99HAZtuZuj6F1huXg==`. The expected value is `4/dpxb3iT4tp/ZCVEwSnEsLxx0bqyhLpdfOpc6fn7OR8+UClSV5n9E6aSS8MPtnRfp32bAb0nmbRn6H8ndwLUQ==`. Re-check the vector against the guide before relying on it.
  - `test_withdraw_funds_permission_sets_can_withdraw`, and the same for `add-withdraw-address` alone.
  - `test_trade_and_query_permissions_map`.
  - `test_kraken_error_array_raises_key_check_error`.
- [ ] **Step 2:** Implement, push, confirm green and commit `feat: Kraken key permission check (M2 task 6)`.

### Task 7: Connect, list and delete exchange keys

**Files:**
- Create: `backend/services/exchange_credential_service_v2.py`
- Create: `backend/api_exchange_key_routes_v2.py` (prefix `/api/exchange-keys`)
- Modify: `backend/app_factory.py` (include the router, add `DELETE` to CORS `allow_methods`), `backend/services/mongo_indexes_v2.py`, `backend/services/secret_hardening_service_v2.py` (redact the field names `api_secret`, `wrapped_key` and `token`)
- Test: `backend/tests/test_exchange_keys.py`

**Interfaces:**
- Consumes: `CredentialSealer` (Task 4), the checkers and `KeyCheckError` (Tasks 5 and 6).
- Produces: `SUPPORTED_EXCHANGES = {"coinbase_advanced": CoinbaseAdvancedKeyChecker, "kraken": KrakenKeyChecker}`.
- Produces: `ExchangeCredentialServiceV2(db, sealer, checkers: dict[str, object])`.
  - `async def connect(user_id: str, exchange: str, api_key: str, api_secret: str, label: str | None) -> dict`:
    1. Check the exchange is supported.
    2. Run the permission check. On `KeyCheckError`, return 400 `"The exchange could not confirm this key's permissions"`.
    3. If `can_withdraw` is true, return 400 `"Keys that can withdraw or move funds are not accepted. Create a key without transfer or withdrawal rights."`.
    4. Seal `{api_key, api_secret}`.
    5. Mark any active record for the same user and exchange as `status: "replaced"` and delete its `sealed` field.
    6. Insert `{id, user_id, exchange, label, key_last4: api_key[-4:], sealed, permissions, status: "active", checked_at, created_at}`.
    - It returns `public_credential(record)`.
  - `async def list(user_id: str) -> list[dict]` and `async def delete(user_id: str, credential_id: str) -> bool`. Delete sets `status: "deleted"`, unsets `sealed`, and only matches the caller's own `user_id`.
  - `public_credential(record) -> dict` returns `id`, `exchange`, `label`, `key_last4`, `permissions` without `raw`, `ip_allowlist`, `status`, `checked_at` and `created_at`. It never returns `sealed`.
- Produces routes, all using `get_current_user`:
  - `POST /api/exchange-keys` taking `{exchange, api_key, api_secret, label?}`. `api_secret` uses `SecretStr`, and `max_length` is 4096 for both fields.
  - `GET /api/exchange-keys`.
  - `DELETE /api/exchange-keys/{id}`.
  - Connect returns 503 `"Key storage is not configured"` when `sealer_from_settings` is None.
- Index: unique `(user_id, exchange)` with `partialFilterExpression={"status": "active"}`, named `uniq_active_credential_per_exchange`.

- [ ] **Step 1: Write the tests** with fake checkers injected through a FastAPI dependency override.
  - `test_withdraw_capable_key_is_rejected_and_not_stored`.
  - `test_permission_check_failure_rejects_the_key`.
  - `test_connect_response_shows_only_last_four`: the response and `GET` contain `key_last4` and no `sealed` field. Neither the full key nor any part of the secret appears.
  - `test_secret_never_reaches_logs`: with `caplog` at DEBUG for the whole connect request, plus the stored document, the secret string appears nowhere.
  - `test_reconnect_replaces_the_previous_key`.
  - `test_member_cannot_delete_another_members_key`: 404, and the record is unchanged.
  - `test_connect_without_vault_config_returns_503`.
- [ ] **Step 2:** Implement, push, confirm green and commit `feat: members connect exchange keys, sealed and permission-checked (M2 task 7)`.

### Task 8: Live routes on the operator's key are admin-only

**Files:**
- Modify: `backend/services/scope_enforcement_middleware_v2.py` (`dispatch`)
- Test: `backend/tests/test_operator_key_routes_admin_only.py`

**Interfaces:**
- Produces: `OPERATOR_KEY_PREFIXES = ("/api/live-readonly/", "/api/live-trading/", "/api/live-approvals")`. For these paths, after the scope check, a non-admin gets 403 with code `FORBIDDEN` and message `"Live routes use the operator's exchange key and are admin-only until per-member exchange routing (M3)"`. `is_ops_admin`'s DEBUG bypass does not apply here. The check uses `is_admin`.

- [ ] **Step 1: Write the failing tests.**
  - `test_member_gets_403_on_live_readonly_status`, plus one route from each prefix.
  - `test_admin_reaches_live_trading_gate`: 200.
  - `test_admin_only_check_runs_even_in_debug`.
- [ ] **Step 2:** Push the tests alone and confirm the red. Today a member gets past the middleware.
- [ ] **Step 3:** Implement, push, confirm green and commit `fix: live routes on the operator's key are admin-only until M3 (M2 task 8)` with the `Failing first:` line.

### Task 9: Short access tokens with rotating refresh cookies

**Files:**
- Create: `backend/services/refresh_token_service_v2.py`
- Modify: `backend/auth_core.py` (`create_access_token`, `login`, `signup`, `logout_all`), `backend/api_routes_v2.py` (auth routes), `backend/services/env_numbers_v2.py`, `backend/services/settings_v2.py`, `backend/runtime_config.py`, `backend/services/mongo_indexes_v2.py`, `.env.example`, `docs/CONFIGURATION.md`
- Test: `backend/tests/test_refresh_tokens.py`; update `test_auth_hardening.py`'s 12-hour expiry test to 15 minutes

**Interfaces:**
- Produces: `NUMERIC_SETTINGS` gains `ACCESS_TOKEN_MINUTES` (int, 15, 5–60) and `REFRESH_TOKEN_DAYS` (int, 14, 1–30). `JWT_EXPIRE_HOURS` is removed. Settings log one deprecation warning when it is still set and otherwise ignore it.
- Produces: `RefreshTokenServiceV2(db)`.
  - `async def issue(user_id: str, family_id: str | None = None) -> str` returns `rt_` plus 48 URL-safe characters. It stores `{token_hash, user_id, family_id, expires_at_ts, used_at: None, revoked: False}`.
  - `async def rotate(token: str) -> tuple[str, str] | None` returns `(user_id, new_token)`. A used token revokes its family and `$inc`s the user's `token_version`, then returns None. So do expired, revoked or unknown tokens, except that they only return None.
  - `async def revoke_family(family_id: str)` and `async def revoke_user(user_id: str)`.
- Produces: `REFRESH_COOKIE = "refresh_token"`, set with HttpOnly, SameSite=Strict, Path=/api/auth, Max-Age of the refresh lifetime, and Secure unless DEBUG.
- Routes:
  - Login and signup also set the cookie.
  - New `POST /api/auth/refresh` reads the cookie and returns a `TokenResponse` with a new cookie, or 401 with the cookie cleared.
  - New `POST /api/auth/logout` revokes the cookie's family and clears it.
  - `logout-all` also calls `revoke_user`. Task 3's `suspend` calls `revoke_user`.
- Index: unique `token_hash`, and a TTL on `expires_at_ts`.

- [ ] **Step 1: Write the failing tests.**
  - `test_access_token_lasts_15_minutes`.
  - `test_refresh_rotates_and_old_token_stops_working`.
  - `test_reused_refresh_token_revokes_every_session`: after A refreshes to B, reusing A gets 401. Then B also gets 401, and an access token issued before gets 401.
  - `test_cookie_flags`: HttpOnly, SameSite=Strict, Path=/api/auth.
  - `test_logout_all_revokes_refresh_tokens`, and `test_suspended_user_cannot_refresh`.
- [ ] **Step 2:** Push the tests alone and confirm the red. Today tokens last 12 hours and there is no refresh route.
- [ ] **Step 3:** Implement, push, confirm green and commit `feat: 15-minute access tokens with rotating refresh cookies (M2 task 9)` with the `Failing first:` line.

### Task 10: Frontend signup with invite, in-memory tokens and silent refresh

**Files:**
- Create: `frontend/src/lib/session.js`
- Modify: `frontend/src/lib/apiClient.js`, `frontend/src/App.js`, `frontend/src/components/Auth.js`
- Test: `frontend/src/__tests__/session.test.js`, `frontend/src/__tests__/auth-signup.test.js`

**Interfaces:**
- Produces: `session.js` exports `getAccessToken()`, `setSession({access_token, user})`, `clearSession()`, `refreshSession(): Promise<boolean>` and `onSessionChange(listener)`. `refreshSession` calls `POST /api/auth/refresh` with `withCredentials: true`, and concurrent callers share one in-flight request.
- `apiClient` reads the token from `getAccessToken()`. On a 401 it calls `refreshSession` once and retries the request once. If the refresh fails, it calls `clearSession()`.
- `App.js` calls `refreshSession()` on mount instead of reading `localStorage`. It removes any stored `token` and `user` keys left by older versions.
- The signup form adds an invite code field and a required terms checkbox linking to `MEMBER_TERMS.md`. The submit body includes `invite_code` and `accept_terms`.

- [ ] **Step 1: Write the tests.**
  - `refreshSession` dedupes two simultaneous calls into one request.
  - A 401 triggers exactly one refresh and one retry. A second 401 clears the session.
  - Nothing is written to `localStorage` after login.
  - The signup submit button stays disabled until terms are ticked, and the posted body includes `invite_code`.
- [ ] **Step 2:** Implement, run `cd frontend && yarn test`, push, confirm the frontend CI job is green and commit `feat: invite signup, in-memory tokens, silent refresh (M2 task 10)`.

### Task 11: Risk settings history

**Files:**
- Modify: `backend/api_routes_v2.py` (`update_bot_config`, new history route), `backend/services/mongo_indexes_v2.py`
- Test: `backend/tests/test_risk_settings_history.py`

**Interfaces:**
- Produces: each `POST /bot-config` that changes a value appends `{user_id, changed_by, changes: {field: {"from": old, "to": new}}, at}` to `risk_settings_history`. Fields whose value did not change are left out. A change of nothing writes no row.
- Produces: `GET /api/bot-config/history?limit=` with a limit of 1 to 500. It returns the caller's rows only, newest first.
- Index: `(user_id, at desc)`.

- [ ] **Step 1: Write the tests.**
  - `test_changed_limits_are_recorded_with_from_and_to`.
  - `test_unchanged_post_writes_no_history`.
  - `test_history_is_scoped_to_the_caller`.
- [ ] **Step 2:** Implement, push, confirm green and commit `feat: risk settings change history (M2 task 11)`.

### Task 12: Cross-user isolation suite

**Files:**
- Test: create `backend/tests/test_cross_user_isolation.py`

**Interfaces:**
- Consumes: `auth_helpers.signup_member` (Task 2). The admin routes (Tasks 2–3), key routes (Task 7) and history route (Task 11).
- Produces three tables in the test module:
  - `USER_SCOPED`: each entry is `(method, path, seed_collection, marker_field)` and covers every route that returns or changes the caller's data. That includes trades, positions, risk-metrics, bot-config and its history, performance metrics, dashboard stats, alerts, ledger entries, ledger rebuild and reconcile, bot start and stop, exchange-keys and live audits.
  - `ADMIN_ONLY`: every `/api/admin/*` route, plus the operator-key prefixes from Task 8.
  - `NOT_USER_DATA`: each entry is `(path, reason)`, for routes like market data, trading mode and readiness.

- [ ] **Step 1: Write the tests.**
  - `test_every_authenticated_route_is_classified`: walk `create_app().routes`, find every route whose dependencies include `get_current_user`, and assert each `(method, path)` appears in exactly one table. A new route without a classification fails CI.
  - `test_member_b_never_sees_member_a_data`, parametrized over `USER_SCOPED` reads. Seed A's document with a unique marker and call as B. The marker must not appear in the response body.
  - `test_member_b_mutations_leave_member_a_untouched`, parametrized over `USER_SCOPED` writes. A's seeded documents are byte-identical afterwards.
  - `test_member_gets_403_on_admin_only_routes`, parametrized over `ADMIN_ONLY`.
- [ ] **Step 2:** Run in CI. Any leak found is fixed in the route in this same task, with the fix commit naming the failing run.
- [ ] **Step 3:** Commit `test: cross-user isolation for every authenticated route (M2 task 12)`.

### Task 13: Pull request

- [ ] **Step 1:** Push and open a draft PR against `main`. The body must include:
  - the spec bullets and roadmap rows covered, with their tasks
  - the red and green runs for Tasks 2, 3, 8 and 9, and for any leak Task 12 found
  - the approved owner decisions
  - upgrade steps for an existing deployment:
    1. Generate the vault key pair.
    2. Give the API only the public key and the worker both.
    3. Set `OPS_ADMIN_EMAILS` to the owner, then log in to receive admin.
    4. Replace `JWT_EXPIRE_HOURS` with `ACCESS_TOKEN_MINUTES`.
    5. Note that existing tokens stop working within 15 minutes.
  - the behavior changes: invite-only signup, live routes admin-only, 15-minute tokens, the refresh cookie, suspension effects, and the new endpoints
- [ ] **Step 2:** Confirm every CI job passes on the PR head.
- [ ] **Step 3:** Run the final whole-branch review and one fix pass, then leave the merge to the owner.
