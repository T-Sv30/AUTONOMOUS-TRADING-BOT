# Milestone 3: Exchanges and Per-Member Live Safety Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make live orders safe before any member trades with their own key, then move exchanges onto one ccxt-backed adapter that the worker builds from each member's own sealed key.

**Architecture:**
- Live fills go into the existing append-only ledger as a separate `live` book, so paper balances are never touched. A cumulative-limits check reads that book before every live order.
- One worker process keeps one async task per member. At bot start the worker opens the member's own active credential and builds that member's `ExchangeAdapter`. Nothing is shared between members except the event loop, the global kill switch and the process.
- A credential health check re-runs the M2 permission checkers when a bot starts and every 12 hours, and applies the three-tier failure policy.

**Tech Stack:** Python 3.12, FastAPI, Motor/MongoDB, ccxt (async, new pin), pytest with pytest-asyncio and recorded exchange responses.

**Spec:** `docs/superpowers/specs/2026-11-24-premium-upgrade-design.md`, section "Milestone 3: Exchanges via ccxt". This plan also draws on the M2 architecture review of 2026-11-29 and the owner's decisions recorded below.

**Status:** Approved. The owner approved all 7 decisions below and Batch A execution on 2026-11-29. PR #5 and PR #6 are merged (main 6d2b4d1).

## Opening: what must exist before any per-member live trading

The owner set these on 2026-11-29. They come first, and nothing in Batch B or later may merge before Batch A is green.

1. **Live fills land in the member's ledger** (Task 1). This gates everything.
2. **Daily loss, open exposure and orders-per-day limits are enforced on live orders**, not only on paper (Task 2). This gates everything.
3. **Five tests from the audit:** cumulative loss limit (Task 2), strategy buy-loop halt (Task 9), worker restart resolving an order by client ID (Task 7), balance-to-ledger gap halt (Task 8), and the credential loader's owner filter (Task 4).
4. **Key re-validation** on bot start and every 12 hours, with the three-tier failure policy (Task 5 and the spec section below).
5. **Engine isolation tests:** A's orders go only through A's adapter, a halt on A leaves B running, and one engine hanging leaves the other running (Task 9).

Owner decisions already made:
- **Engine layout:** a shared worker, one async task per member, and an adapter built from the member's own key at bot start.
- **The 100-bot cap:** reading active configs with `to_list(100)` silently drops member 101. That becomes a hard error with a logged critical alert (Task 6).
- **The KMS launch blocker:** before the first member trades with real money, the vault private key moves to AWS KMS. See `docs/DEPLOY_RAILWAY.md`. That is a release gate for M8, not an M3 task. Task 4 keeps the opener behind one function so the swap touches one file.

### Spec section: key re-validation failure policy (owner-approved 2026-11-29)

A stored credential is re-checked with the same `KeyPermissions` checkers M2 uses at connect. The worker runs the check because the API cannot open keys. It runs when a member's bot starts and every 12 hours after that. An exchange auth or permission error during an order also counts as a failed check.

| Finding | Credential | Member's bot | Alerts |
| --- | --- | --- | --- |
| The key gained withdraw or transfer rights | `status: "suspended"`, `suspended_reason: "can_withdraw"` | Hard stop now. No order is placed with it again. | Critical to member and every admin |
| The key is revoked or invalid, or has lost trade rights | `status: "suspended"`, `suspended_reason: "invalid"` or `"no_trade"` | Bot stopped. Positions are left as they are. | Critical to member and every admin |
| Exchange timeout, 5xx or rate limit | Unchanged. `check_failures` is incremented. | Keeps running | Warning to member. After 3 consecutive failures spanning at least 1 hour, the credential is treated as invalid. |

- A suspended credential is never reactivated automatically. The member connects a key again.
- Every outcome is written to `credential_checks` with the credential id, the result, the failure count and the time. The record never contains the key or the secret.
- Other members are never affected by one member's check.

## Decisions for the owner

These are the plan's own calls. The owner approved all 7 on 2026-11-29.

1. **One ledger, two books.** Ledger entries gain `book: "paper" | "live"`. Existing entries have no `book` field and read as paper. Every paper reader (`rebuild_from_ledger`, `reconcile`, portfolio state) filters to paper. The alternative is a separate `live_ledger_entries` collection, which is safer against a missed filter but duplicates the ledger code. The plan keeps one collection and adds a test that every ledger query names a book.
2. **Daily loss counts realized and unrealized.** "Daily loss" is the live book's realized P&L since 00:00 UTC, plus the unrealized P&L of open live positions marked at the exchange's current bid. Fees count as losses. Realized-only would let a falling open position slip past the limit.
3. **Default live limits** come from the existing phase 19 defaults: daily loss 10 USD, daily notional 50 USD, 1 open order, and 20 orders per UTC day. Open exposure, the summed cost basis of open live positions, defaults to 50 USD. Members may lower a limit but not raise it above the operator's caps in settings.
4. **Breach behavior.** A daily loss breach refuses the order and creates a member-scoped halt that lifts at the next 00:00 UTC, or earlier if an admin releases it. An exposure, orders-per-day or daily-notional breach only refuses that order. Every breach writes an audit row and an alert.
5. **Re-check every 12 hours**, inside the owner's 6 to 24 hour range.
6. **ccxt pin:** the newest ccxt release on PyPI when Task 3 starts, pinned exactly in `requirements.txt` and recorded in the commit. Only `ccxt.async_support` is used.
7. **Live routes move to the caller's own key** (Task 10). They stay behind `LiveTradingGateV2`, manual approval and the kill switch. Autonomous live trading stays off for everyone in M3.

## Global Constraints

- **Branch and PR:** one branch, `feat/m3-exchanges`, brought up to date with `main` after #5 and #6 merged. One PR, and the owner merges. Batch A may go up first as its own PR if the owner prefers.
- **Safety only gets stricter.** Nothing may weaken the kill switch, the live gate, approval challenges, halts or the paper-to-live stages.
- **No live exchange calls in tests or CI.** Adapters take an injected exchange object. Tests use recorded responses under `backend/tests/fixtures/ccxt_*`.
- **Secrets never reach Mongo, logs, alerts or responses in plain text.** The plaintext exists only inside the worker, for the life of one adapter.
- **Autonomous live trading stays off.** M3 adds no path that enables it.
- **Every credential read filters on the owner and on `status: "active"`.**
- **Changed behavior gets a red run** before its fix, with the `Failing first:` line, as in M2. New code lands with its tests.
- **CI is the source of truth.** It runs Python 3.12. The phone cannot run the backend suite.

## Review Focus

1. **A partial fill followed by a cancel.** The ledger holds exactly the filled part, with its fee, and the limits see it. Test in Task 1: `test_partial_fill_then_cancel_records_only_the_filled_part`.
2. **The same exchange trade reported twice**, once by the order response and once by a later `fetch_my_trades`. One ledger entry results. Test in Task 1: `test_same_trade_id_is_recorded_once`.
3. **The limit check runs while another order for the same member is in flight.** Two concurrent orders must not both pass a limit that only one fits. Test in Task 2: `test_concurrent_orders_cannot_both_use_the_last_headroom`.
4. **The worker restarts with a member's order in `submit_unknown`.** That member's bot does not place a new order until the old one is resolved, and the old one is never re-submitted. Test in Task 7.
5. **A member's key is revoked on the exchange mid-day.** The next order attempt suspends the credential and stops only that member's bot. Test in Task 5: `test_auth_error_during_order_suspends_only_that_member`.

---

## Batch A: the gate (Tasks 1 and 2)

### Task 1: Live fills land in the member's ledger

**Files:**
- Create: `backend/services/live_fill_recorder_v2.py`
- Modify: `backend/services/ledger_service_v2.py` (the `book` field, and every query filters by book), `backend/services/portfolio_service_v2.py` (paper readers pass `book="paper"`), `backend/services/live_trading_service_v2.py` (record fills after `finalized_from_order` and after `resolve_unknown`), `backend/services/mongo_indexes_v2.py`
- Test: `backend/tests/test_live_fill_recorder.py`, plus updates to `test_phase4_ledger_reconciliation.py`

**Interfaces:**
- Produces: `PAPER_BOOK = "paper"` and `LIVE_BOOK = "live"` in `ledger_service_v2`. `append_entry` stores `book` (default `PAPER_BOOK`) and includes it in `stable_entry_id`. `list_entries`, `rebuild_from_ledger` and `reconcile` gain `book: str = PAPER_BOOK`. Their queries use `{"book": {"$in": [None, PAPER_BOOK]}}` for paper and `{"book": LIVE_BOOK}` for live.
- Produces: `@dataclass(frozen=True) class ExchangeFill` with:
  - `exchange: str`, `trade_id: str`, `order_id: str | None`, `client_order_id: str | None`
  - `symbol: str`, `side: Literal["BUY", "SELL"]`
  - `price: float`, `base_units: float`, `quote_cost: float`
  - `fee_amount: float` (the fee in `fee_currency`, not converted to USD), `fee_currency: str`, `filled_at: str`
- Produces: `class LiveFillRecorderV2(db)`.
  - `async def record(user_id: str, fill: ExchangeFill, live_order_id: str | None) -> list[dict] | None` writes the ledger entries for one exchange trade into the live book. It returns None when that trade was already recorded.
  - A buy uses `record_buy_fill`, with `notional_usd=quote_cost` and `fee_usd`.
  - A sell computes the sold cost basis from the live book's average cost for that symbol, then calls `record_sell_fill` with realized P&L equal to proceeds minus cost basis minus fee.
  - A sell larger than the live position raises `LiveLedgerError("sell exceeds live position")` and records nothing. The caller turns that into a reconciliation halt.
- Produces: `async def live_position(user_id: str, symbol: str) -> dict` returning `{"base_units", "cost_basis", "avg_cost"}` from the live book.
- Idempotency: the unique index `uniq_live_fill_trade` on `(user_id, book, exchange, trade_id)` is partial on `book: "live"`. A duplicate-key error on insert means the trade is already recorded.
- Fee in a non-USD currency: converted with the fill's own price when the fee is in the base currency. Any other currency raises `LiveLedgerError` and halts, because a guessed fee would make the limits wrong.

- [ ] **Step 1: Write the tests.**
  - `test_buy_fill_writes_live_book_entries_and_leaves_paper_untouched`: seed a paper buy, record a live buy. `rebuild_from_ledger(book="paper")` is unchanged, and `live_position` shows the live units.
  - `test_same_trade_id_is_recorded_once`: recording the same `ExchangeFill` twice writes 2 entries (fill and fee), and the second call returns None.
  - `test_partial_fill_then_cancel_records_only_the_filled_part`: an order for 0.002 BTC fills 0.0005 BTC in one trade and is then cancelled. Live units equal 0.0005, and the fee is from that trade only.
  - `test_sell_realizes_pnl_against_live_average_cost`: buy 0.001 at 50,000, buy 0.001 at 60,000, sell 0.001 at 58,000 with a 0.10 fee. Realized P&L equals 58 minus 55 minus 0.10, which is 2.90.
  - `test_sell_larger_than_live_position_records_nothing_and_raises`.
  - `test_fee_in_base_currency_is_converted_and_unknown_currency_raises`.
  - `test_every_ledger_query_names_a_book`: wrap `db.ledger_entries` so every `find`, `count_documents` and `aggregate` asserts the filter contains `book`, then run rebuild, reconcile, list and dashboard stats.
  - `test_filled_manual_live_order_records_its_fill`: through `LiveTradingServiceV2` with a fake adapter, a filled order leads to live-book entries keyed by that order's `client_order_id`.
- [ ] **Step 2:** Push the tests that change existing behavior, the book filter and the manual order recording, alone. Confirm the red run.
- [ ] **Step 3:** Implement. Push, confirm green, and commit `feat: live fills land in the member's live ledger book (M3 task 1)` with the `Failing first:` line.

### Task 2: Cumulative live limits

**Files:**
- Create: `backend/services/live_limits_v2.py`
- Modify: `backend/services/live_risk_decision_service_v2.py` (call the limits after the per-order checks), `backend/services/live_manual_order_lifecycle_service_v2.py` (`risk_checked` passes the reference price), `backend/services/live_pre_submit_safety_service_v2.py` (honor the expiry of a daily-loss halt), `backend/services/settings_v2.py` and `backend/services/env_numbers_v2.py` (operator caps), `backend/api_routes_v2.py` (bot-config accepts the member's lower limits), `.env.example`, `docs/CONFIGURATION.md`
- Test: `backend/tests/test_live_limits.py`

**Interfaces:**
- Consumes: `LIVE_BOOK`, `live_position` and the live ledger entries from Task 1.
- Produces: `NUMERIC_SETTINGS` gains these operator caps:

  | Setting | Type | Default | Range |
  | --- | --- | --- | --- |
  | `LIVE_MAX_DAILY_LOSS_USD` | float | 10 | 0.01–10000 |
  | `LIVE_MAX_DAILY_NOTIONAL_USD` | float | 50 | 1–100000 |
  | `LIVE_MAX_OPEN_EXPOSURE_USD` | float | 50 | 1–100000 |
  | `LIVE_MAX_ORDERS_PER_DAY` | int | 20 | 1–1000 |
  | `LIVE_MAX_OPEN_ORDERS` | int | 1 | 1–20 |

- Produces: `@dataclass(frozen=True) class LiveLimits` with the same five fields. `LiveLimits.effective(settings, user_config)` returns the lower of the operator cap and the member's own value for each field. A member value above the cap is clamped, and the bot-config route returns 400 for it.
- Produces: `@dataclass(frozen=True) class LiveUsage` with these fields:
  - `day_start: str`, the latest 00:00 UTC
  - `realized_pnl_usd: float` and `unrealized_pnl_usd: float`
  - `daily_loss_usd: float`, which is the larger of 0 and minus (realized plus unrealized)
  - `daily_notional_usd: float`, `orders_today: int`, `open_orders: int` and `open_exposure_usd: float`
- Produces: `class LiveLimitsServiceV2(db, bid_for: Callable[[str], Awaitable[float]])` with:
  - `async def usage(user_id: str, now: datetime) -> LiveUsage`. Orders today counts this member's live orders, of any outcome, created since `day_start`. Open orders counts orders not in a terminal state. A `submit_unknown` order counts as open.
  - `async def check(user_id: str, symbol: str, side: str, notional_usd: float, now: datetime) -> LimitDecision`. `LimitDecision` has `allowed: bool`, `breached: list[str]` and `usage: LiveUsage`. A buy adds `notional_usd` to daily notional and to open exposure before comparing. A sell adds to daily notional only. Breach names are `daily_loss`, `daily_notional`, `open_exposure`, `orders_per_day` and `open_orders`.
  - A failure to compute usage fails closed: `allowed=False`, `breached=["usage_unavailable"]`. That covers a database error and a missing bid for an open position.
- Concurrency: `check` and the order's move to `risk_checked` run while holding the existing `execution_locks` lock keyed `live_limits:{user_id}`, so two orders for one member are checked one after the other. The lock is released after submit or failure, and it expires after 60 seconds.
- Breach effects:
  - `daily_loss` creates a member-scoped halt with `scope: "user"` and `expires_at` at the next 00:00 UTC.
  - Every breach writes a `live_limit_breached` audit row and an alert.
  - The pre-submit safety check treats an expired halt as released.

- [ ] **Step 1: Write the tests** with a fake bid function and seeded live-book entries.
  - `test_cumulative_loss_limit_refuses_the_next_order_and_halts_until_utc_midnight`: realized losses of 6 and then 4.50 USD with a 10 USD cap. The next buy is refused with `daily_loss`. A user halt exists whose `expires_at` is the next 00:00 UTC. The day after, the halt is gone and the order is allowed.
  - `test_unrealized_loss_counts`: an open position bought at 100 and bid at 90, on a 1 USD-notional basis with a cap under the drop, refuses a new buy.
  - `test_open_exposure_includes_the_new_order`: exposure 45, a 10 USD buy and a 50 cap give `open_exposure`. A 10 USD sell is allowed.
  - `test_orders_per_day_counts_every_outcome`: rejected, failed and filled orders all count. The 21st order of the day is refused.
  - `test_submit_unknown_counts_as_open`.
  - `test_member_cannot_raise_a_limit_above_the_operator_cap`: bot-config returns 400, and the effective limit stays at the cap.
  - `test_usage_failure_fails_closed`: the bid function raises, so the result is `allowed=False` with `usage_unavailable`.
  - `test_concurrent_orders_cannot_both_use_the_last_headroom`: two concurrent 10 USD buys with 15 USD of exposure headroom. Exactly one passes.
  - `test_manual_live_order_is_blocked_by_limits`: through `LiveTradingServiceV2`, a non-dry-run order over the daily notional limit ends `blocked`, and the adapter is never called.
- [ ] **Step 2:** Push the tests alone and confirm the red. Today only the per-order notional is checked.
- [ ] **Step 3:** Implement. Push, confirm green, and commit `fix: daily loss, exposure and order-count limits on live orders (M3 task 2)` with the `Failing first:` line.

**Batch A review gate.** A reviewer checks Tasks 1 and 2 together against the Review Focus items 1 to 3 before Batch B starts.

---

## Batch B: adapters and keys (Tasks 3 to 6)

### Task 3: ExchangeAdapter interface, paper adapter and ccxt adapter

**Files:**
- Create: `backend/services/exchange_adapter_v2.py` (the protocol and shared types), `backend/services/ccxt_adapter_v2.py`, `backend/tests/fixtures/ccxt_coinbase_*.json`, `backend/tests/fixtures/ccxt_kraken_*.json`
- Modify: `backend/services/paper_execution_adapter_v2.py` (implement the protocol), `backend/requirements.txt` (the ccxt pin)
- Test: `backend/tests/test_ccxt_adapter.py`

**Interfaces:**
- Produces: `class ExchangeAdapter(Protocol)` with these async methods:
  - `fetch_ticker(symbol) -> Ticker`, where `Ticker` has `bid`, `ask`, `last` and `at`
  - `fetch_candles(symbol, timeframe, limit) -> list[Candle]`
  - `fetch_balances() -> dict[str, float]` and `fetch_open_orders(symbol | None) -> list[dict]`
  - `create_market_order(symbol, side, *, quote_usd=None, base_units=None, client_order_id) -> OrderResult`
  - `fetch_order_by_client_id(client_order_id, symbol) -> OrderResult | None`
  - `fetch_fills(order_id, symbol) -> list[ExchangeFill]`, `cancel_order(order_id, symbol) -> None` and `close() -> None`
- Produces: `OrderResult` with `order_id`, `client_order_id`, `status` (one of `open`, `filled`, `partially_filled`, `canceled` or `rejected`), `filled_base`, `average_price` and `fills: list[ExchangeFill]`.
- Produces: `class AdapterAuthError` for revoked keys and permission errors, `class AdapterUnavailable` for timeouts, 5xx and rate limits, and `class AdapterUnknownOutcome` for a sent order whose result is unknown. The ccxt adapter maps ccxt's `AuthenticationError` and `PermissionDenied` to the first, `NetworkError`, `ExchangeNotAvailable` and `RateLimitExceeded` to the second, and any exception after the order request is sent to the third.
- Produces: `CcxtAdapterV2(exchange_id: Literal["coinbase_advanced", "kraken"], api_key, api_secret, *, exchange_factory=None)`. `coinbase_advanced` maps to ccxt `coinbase`, and `kraken` to ccxt `kraken`. The exchange is created with `enableRateLimit=True`. Client order ids are sent as `client_order_id` for Coinbase and `cl_ord_id` for Kraken. Read the pinned ccxt version's docs for both, and record the field names in the fixtures.
- An allowlist is written in code: `SUPPORTED = {"coinbase_advanced", "kraken"}`. Any other id raises.

- [ ] **Step 1: Write the tests** against a fake ccxt exchange that replays the fixtures.
  - `test_market_buy_maps_to_filled_order_result_with_fills`.
  - `test_partial_fill_maps_to_partially_filled`.
  - `test_auth_error_maps_to_adapter_auth_error_and_secret_not_in_message`.
  - `test_timeout_before_send_is_unavailable_and_after_send_is_unknown_outcome`.
  - `test_client_order_id_is_sent_in_the_exchange_specific_field`.
  - `test_paper_adapter_satisfies_the_protocol`: use `typing.runtime_checkable`, and run one buy through it.
- [ ] **Step 2:** Implement. Push, confirm green, and commit `feat: ExchangeAdapter interface with ccxt and paper adapters (M3 task 3)`.

### Task 4: Credential loader

**Files:**
- Create: `backend/services/credential_loader_v2.py`
- Test: `backend/tests/test_credential_loader.py`

**Interfaces:**
- Consumes: `CredentialOpener` and `opener_from_settings` (M2 task 4), and `CcxtAdapterV2` (Task 3).
- Produces: `class CredentialLoaderV2(db, opener, adapter_factory=CcxtAdapterV2)` with `async def adapter_for(user_id: str, exchange: str) -> ExchangeAdapter`. It reads with `{"user_id": user_id, "exchange": exchange, "status": "active"}` only, opens the record, builds the adapter, and drops the plaintext dict. It raises `NoActiveCredential` when no record matches, and `CredentialSuspended` when the newest record is suspended.
- The opener is obtained only through `opener_from_settings`. The KMS swap changes that function and nothing here.

- [ ] **Step 1: Write the tests.**
  - `test_loader_returns_only_the_owners_active_key`: seed active keys for A and B. `adapter_for(A)` gets A's key material only, checked through a capturing factory.
  - `test_loader_refuses_another_users_record_even_by_id`: there is no API that takes a credential id, and a test pins that.
  - `test_replaced_pending_deleted_and_suspended_records_are_never_opened`.
  - `test_api_process_cannot_build_a_loader`: with `RUNTIME_ROLE=api`, `opener_from_settings` returns None, and the loader constructor raises.
- [ ] **Step 2:** Implement. Push, confirm green, and commit `feat: credential loader reads only the owner's active key (M3 task 4)`.

### Task 5: Key re-validation with the three-tier policy

**Files:**
- Create: `backend/services/credential_health_v2.py`
- Modify: `backend/services/exchange_key_permissions_v2.py` (split `KeyCheckError` into `KeyRejected` for the key's own fault and `KeyCheckUnavailable` for the exchange's fault, both subclasses of `KeyCheckError` so M2 callers are unchanged), `backend/services/mongo_indexes_v2.py` (`credential_checks`)
- Test: `backend/tests/test_credential_health.py`

**Interfaces:**
- Consumes: the checkers (M2 tasks 5 and 6), the opener, and `AlertService`.
- Produces: `RECHECK_INTERVAL_SECONDS = 12 * 3600`, `UNAVAILABLE_LIMIT = 3` and `UNAVAILABLE_MIN_SPAN_SECONDS = 3600`.
- Produces: `class CredentialHealthV2(db, opener, checkers, alerts)` with these methods:
  - `async def check(credential: dict, now: datetime) -> HealthResult`, where `HealthResult.outcome` is one of `ok`, `can_withdraw`, `invalid`, `no_trade` or `unavailable`. It applies the policy table in the spec section above.
  - `async def due(now: datetime) -> list[dict]` returns active credentials whose `checked_at` is older than the interval.
  - `async def on_order_auth_error(user_id: str, exchange: str, now: datetime) -> None` applies the `invalid` row.
- Produces: a credential's `status` may become `"suspended"`, with `suspended_reason` and `suspended_at`. `list` in the M2 service shows suspended records, and only `active` ones are ever opened.

- [ ] **Step 1: Write the tests**, one per row of the policy table, plus these:
  - `test_withdraw_rights_gained_suspends_and_stops_the_bot`: sets `bot_configs.is_active = False` for that member only, and alerts the member and each admin.
  - `test_three_unavailable_checks_over_an_hour_suspend_as_invalid`, and `test_three_unavailable_checks_within_ten_minutes_do_not`.
  - `test_ok_check_resets_the_failure_count`.
  - `test_auth_error_during_order_suspends_only_that_member`.
  - `test_check_record_contains_no_key_material`.
- [ ] **Step 2:** Implement. Push, confirm green, and commit `feat: re-validate stored keys with the three-tier policy (M3 task 5)`.

### Task 6: Worker builds per-member adapters and refuses to drop bots

**Files:**
- Modify: `backend/services/bot_manager.py`, `backend/services/bot_engine.py` (take an `ExchangeAdapter` and use it for prices and orders), `backend/worker.py` (run `CredentialHealthV2` due checks every 10 minutes)
- Test: `backend/tests/test_bot_manager_per_member.py`

**Interfaces:**
- Consumes: `CredentialLoaderV2.adapter_for` (Task 4), `CredentialHealthV2.check` (Task 5), and `LiveLimitsServiceV2` (Task 2).
- Produces: `MAX_ACTIVE_BOTS = 100` in `bot_manager`. The manager reads active configs with `to_list(MAX_ACTIVE_BOTS + 1)`. When more than `MAX_ACTIVE_BOTS` come back, it does three things:
  1. Logs `bot_capacity_exceeded` at CRITICAL.
  2. Emits a critical alert to every admin, deduplicated for one hour.
  3. Starts no new bot that cycle. Running bots keep running.
- It never silently drops a member. Raising the cap is a code change.
- Produces: `start_bot(user_id)` runs the health check first. Then it builds the adapter. A paper member, which is every member in M3, gets the paper adapter fed by the shared market data. A failed check or a missing credential stops that member's start with an alert, and other members are unaffected.

- [ ] **Step 1: Write the tests.**
  - `test_101_active_configs_is_a_critical_alert_not_a_silent_drop`: no new bot starts, and the alert names the count.
  - `test_each_member_gets_an_adapter_from_their_own_key`.
  - `test_failed_health_check_blocks_only_that_members_start`.
- [ ] **Step 2:** Implement. Push, confirm green, and commit `feat: per-member adapters at bot start, hard error past 100 bots (M3 task 6)`.

---

## Batch C: recovery and proof (Tasks 7 to 9)

### Task 7: Worker restart resolves unknown orders by client ID

**Files:**
- Create: `backend/services/unknown_order_resolver_v2.py`
- Modify: `backend/worker.py` (resolve on start before any bot starts, then every 5 minutes)
- Test: `backend/tests/test_unknown_order_resolver.py`

**Interfaces:**
- Consumes: `LiveTradingServiceV2.resolve_unknown`, generalized to call `ExchangeAdapter.fetch_order_by_client_id`, `LiveFillRecorderV2.record` (Task 1) and `CredentialLoaderV2` (Task 4).
- Produces: `async def resolve_all(now) -> list[dict]`, run once at startup. Each `submit_unknown` order is resolved by its own member's adapter. Found orders become filled, rejected or canceled, with their fills recorded. Orders not found after 15 minutes become `failed`, with an alert. An order is never re-submitted.
- A member with an unresolved order gets no new live order, which the existing pre-submit check already enforces. Their paper bot may run.

- [ ] **Step 1: Write the tests.**
  - `test_restart_resolves_a_filled_unknown_order_and_records_its_fills_once`.
  - `test_resolution_never_calls_create_market_order`, using a spy adapter.
  - `test_not_found_after_fifteen_minutes_marks_failed_and_alerts`.
  - `test_lookup_unavailable_leaves_the_order_unknown_and_blocks_new_orders`.
- [ ] **Step 2:** Implement. Push, confirm green, and commit `feat: resolve unknown live orders by client id on worker start (M3 task 7)`.

### Task 8: Balance-to-ledger gap halts the member

**Files:**
- Create: `backend/services/live_balance_reconciler_v2.py`
- Modify: `backend/worker.py` (every 15 minutes for members with a live book)
- Test: `backend/tests/test_live_balance_reconciler.py`

**Interfaces:**
- Consumes: `ExchangeAdapter.fetch_balances` and `live_position` (Task 1).
- Produces: `GAP_TOLERANCE_BASE = 1e-8` and `GAP_TOLERANCE_PCT = 0.005`. For each symbol in the live book, it compares the exchange balance of the base asset with the live book's units. A gap above both tolerances creates a member-scoped halt `live_balance_gap` that needs an admin release, writes a reconciliation requirement, and alerts the member and each admin.
- The exchange may hold more of the asset than the bot bought, for example the member's own coins. Only exchange holdings below the book count as a gap. Exchange holdings above the book are recorded as `external_balance` and allowed.

- [ ] **Step 1: Write the tests.**
  - `test_exchange_below_ledger_beyond_tolerance_halts`.
  - `test_external_extra_balance_is_not_a_gap`.
  - `test_within_tolerance_is_quiet`.
  - `test_balance_fetch_unavailable_does_not_halt_but_alerts_after_three_failures`.
- [ ] **Step 2:** Implement. Push, confirm green, and commit `feat: halt a member when exchange balance falls below the live ledger (M3 task 8)`.

### Task 9: Engine safety and isolation suite

**Files:**
- Create: `backend/tests/test_engine_isolation.py` and `backend/tests/test_strategy_buy_loop_halt.py`
- Modify: only what the tests expose.

**Interfaces:**
- Consumes: `BotManager`, `BotEngine`, the adapters, `LiveLimitsServiceV2`, `LivePreSubmitSafetyServiceV2` and fake adapters that record every call.

- [ ] **Step 1: Write the tests.**
  - `test_strategy_that_buys_every_cycle_halts_at_the_limit`: a strategy that always signals buy, against a recording adapter, with daily notional at 50 USD and orders at 10 USD each. Exactly 5 orders reach the adapter, then the limit refuses and a halt or refusal is recorded. Run 20 cycles.
  - `test_members_orders_go_only_through_their_own_adapter`: A and B run together. Every call on A's adapter carries A's orders, and B's adapter sees none of them.
  - `test_halt_on_a_leaves_b_running`: a user-scoped halt on A stops A's orders, and B keeps placing orders.
  - `test_kill_switch_stops_both`.
  - `test_one_engine_hanging_leaves_the_other_running`: A's adapter awaits forever on `fetch_ticker`. B completes at least 3 cycles in the same period. A's cycle has a timeout of `CYCLE_TIMEOUT_SECONDS = 30`, and it is recorded as `engine_cycle_timeout`.
  - `test_one_engine_raising_leaves_the_other_running`.
- [ ] **Step 2:** Fix whatever fails, in the module it touches, with the failing run named in the fix commit. The likely one is the per-cycle timeout in `BotEngine`.
- [ ] **Step 3:** Commit `test: engine isolation and buy-loop halt suite (M3 task 9)`.

---

## Batch D: routes and market data (Tasks 10 to 12)

### Task 10: Live routes use the caller's own key

**Files:**
- Modify: `backend/services/scope_enforcement_middleware_v2.py` (remove the M2 admin-only rule for members who have an active credential), `backend/services/live_trading_service_v2.py` and `backend/services/live_readonly_service_v2.py` (take an adapter from `CredentialLoaderV2` for the caller), `backend/api_routes_v3.py`
- Test: update `test_operator_key_routes_admin_only.py` into `test_live_routes_per_member.py`

**Interfaces:**
- The API cannot open keys. Live route calls are therefore queued as `live_requests` documents for the worker, which places them through the member's adapter, and the API polls the result. The first-version contract:
  - `POST` returns 202 with a request id.
  - `GET /api/live-trading/requests/{id}` returns the outcome.
  - The approval challenge is verified in the API before the request is queued.
- The operator's global `COINBASE_EXCHANGE_*` key is no longer used by any route. It is removed from settings in Task 12.

- [ ] **Step 1: Write the tests.**
  - `test_member_live_preview_uses_their_own_adapter`.
  - `test_member_without_an_active_key_gets_409`.
  - `test_queued_order_is_placed_by_the_worker_with_limits_applied`.
  - `test_member_cannot_read_another_members_live_request`, which the isolation suite also classifies.
- [ ] **Step 2:** Push the tests alone, confirm the red, implement, and commit `feat: live routes act on the caller's own key through the worker (M3 task 10)` with the `Failing first:` line.

### Task 11: Market data moves to the adapter

**Files:**
- Modify: `backend/services/market_data_service.py` (the `live` source reads tickers and candles through a public, keyless `CcxtAdapterV2`, and `simulated` and `replay` are unchanged)
- Test: `backend/tests/test_market_data_via_adapter.py`

- [ ] **Step 1: Write the tests.**
  - `test_live_source_reads_bid_and_ask_through_the_adapter`.
  - `test_candles_seen_are_stored_for_replay`.
  - `test_adapter_unavailable_raises_market_data_unavailable`.
- [ ] **Step 2:** Implement. Push, confirm green, and commit `refactor: market data through the exchange adapter (M3 task 11)`.

### Task 12: Remove the operator key and open the PR

- [ ] **Step 1:** Remove `COINBASE_EXCHANGE_*` from settings, `.env.example` and the docs, along with the old hand-written Coinbase execution adapter once nothing imports it. Run the import validation test.
- [ ] **Step 2:** Update `docs/CONFIGURATION.md` ("Upgrading to M3"), `ARCHITECTURE.md` and `docs/DEPLOY_RAILWAY.md`. The KMS launch blocker stays listed.
- [ ] **Step 3:** Run the final whole-branch review and one fix pass. Mark the PR ready. Do not merge.
