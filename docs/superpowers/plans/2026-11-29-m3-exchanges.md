# Milestone 3: Exchanges and Per-Member Live Safety Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make live orders safe before any member trades with their own key, then move exchanges onto one ccxt-backed adapter that the worker builds from each member's own sealed key.

**Architecture:**
- Live fills go into the existing append-only ledger as a separate `live` book, so paper balances are never touched. A cumulative-limits check reads that book before every live order.
- One worker process keeps one async task per member. At bot start the worker opens the member's own active credential and builds that member's `ExchangeAdapter`. Nothing is shared between members except the event loop, the global kill switch and the process.
- A credential health check re-runs the M2 permission checkers when a bot starts and every 12 hours, and applies the three-tier failure policy.

**Tech Stack:** Python 3.12, FastAPI, Motor/MongoDB, ccxt (async, new pin), pytest with pytest-asyncio and recorded exchange responses.

**Spec:** `docs/superpowers/specs/2026-11-24-premium-upgrade-design.md`, section "Milestone 3: Exchanges via ccxt". This plan also draws on the M2 architecture review of 2026-11-29 and the owner's decisions recorded below.

**Status:** Approved. The owner approved all 7 decisions below and Batch A execution on 2026-11-29. PR #5 and PR #6 are merged (main 6d2b4d1). Batches A-C are complete on `feat/m3-exchanges` at `b9ee25d` and are open as draft PR #7. Batch D is approved 2026-12-21 and expanded below; the owner's three open items (D0 orjson strategy, state-name confirmation, Task 12 triage table) are captured as noted.

**Batch D architecture rule (owner, 2026-12-21).** `live_order_transitions` (hash-chained, unique on `(order_id, sequence)`), `live_halts`, the unknown-order resolver and the pre-submit block stay the *only* source of order-outcome truth. The new `live_requests` collection is a thin queue of pending route calls and *never* duplicates order state. Every outcome a member or admin sees is projected from the transitions log plus the halt and credential rows, not from queue fields.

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

## Batch D: routes and market data (Tasks D0, 10a, 10b, 11, 12)

Branch stays on `feat/m3-exchanges` at head `b9ee25d`. No restack. PR #7 stays draft. Each task stops at its own review gate; nothing is merged until Task 12 Step 5.

### Task D0: Unblock CI (orjson transitive CVEs)

CI on `b9ee25d` is red. Only the "Backend lint, security, and dependency audit" job fails: `pip-audit` reports `orjson 3.13.0` with PYSEC-2026-4403..4406, no upstream fix. `orjson` is a transitive dependency of `ccxt==4.5.95` (hard pin `orjson<4,>=3.11.9` in ccxt's own setup metadata). It is not in `backend/requirements.txt`; no `import orjson` exists anywhere under `backend/`. "Safety only gets stricter": the owner chooses the strategy before Task 10a begins.

**Read-only investigation (done 2026-12-21, controller):**
- (a) `pipdeptree -r -p orjson` is blocked on this environment (numpy/pydantic-core fail to build on Termux Python 3.14). CI log confirms the dependency chain: `orjson ← ccxt==4.5.95`.
- (b) `grep -rn orjson backend --include=*.py`: zero matches. Backend code never imports orjson directly.
- (c) Option C feasibility: ccxt declares `orjson<4,>=3.11.9` as a hard install dependency. pip refuses to install ccxt without a matching orjson. Option C therefore reduces to Option B (fork ccxt or patch setup metadata).

**Decision (owner, 2026-12-21): Option A, with guards.** B and C are impractical because ccxt hard-pins orjson. The waiver must not rot: CI fails after the review date and CI fails if anyone imports orjson directly (which keeps the "no direct use" premise true).

`pip-audit`'s `--ignore-vuln` takes **one ID per flag** and may be repeated (confirmed via `python -m pip_audit --help`). The step that shipped in `.github/workflows/ci.yml` is the source of truth; the plan quotes it verbatim so the two cannot drift. If this block and the YAML disagree, the YAML wins — update the plan here:

```yaml
      - name: Dependency audit
        run: |
          python -m pip_audit -r requirements.txt \
            --ignore-vuln PYSEC-2026-4403 \
            --ignore-vuln PYSEC-2026-4404 \
            --ignore-vuln PYSEC-2026-4405 \
            --ignore-vuln PYSEC-2026-4406
      - name: orjson waiver guards
        run: |
          set -euo pipefail
          review_by=$(grep '^review-by:' ../docs/security/VULN_WAIVERS.md | awk '{print $2}')
          today=$(date -u +%Y-%m-%d)
          if [[ "$today" > "$review_by" ]]; then
            echo "orjson waiver expired on $review_by (today=$today); revisit docs/security/VULN_WAIVERS.md" >&2
            exit 1
          fi
          if grep -R --include='*.py' -nE '^[[:space:]]*(import[[:space:]]+orjson|from[[:space:]]+orjson)' . ; then
            echo "orjson is directly imported in backend/; the transitive-only waiver no longer applies" >&2
            exit 1
          fi
```

Both steps inherit the job's `working-directory: backend`, so the `review-by` grep reads `../docs/security/VULN_WAIVERS.md` and the direct-import grep walks `backend/`. `docs/security/VULN_WAIVERS.md` carries the four CVE ids, waived-by (owner), date (2026-12-21), the "why Option B/C are unavailable" section, exposure analysis (memory-safety and key-substitution classes split by parse vs serialize path, with reachability bounded by trusted counterparties on the parse side and controlled inputs on the serialize side), review date 2027-01-31, and revisit triggers (ccxt pin bumped, upstream orjson patch released, a new CVE on orjson, any direct import appearing under `backend/`). Do **not** downgrade orjson (older 3.x releases are affected by the same advisories).

- [x] **Step 1 (2026-12-21):** CI step replaced and waiver guards added; `docs/security/VULN_WAIVERS.md` written.
- [ ] **Step 2:** Push on `feat/m3-exchanges`, confirm CI green on PR #7, commit `chore: waive orjson transitive CVEs with review date (M3 D0)`.

### Task 10a: `live_requests` queue, worker loop, member routes

**Scope rule (owner, 2026-12-21).** `live_order_transitions` + `live_halts` + the resolver + the pre-submit block stay the sole order-outcome truth. The queue only carries *which route call to run next* and *where to find its outcome*; it never names an order state.

**Files:**
- Create: `backend/services/live_request_queue_v2.py` (model + CAS helpers), `backend/services/live_request_worker_v2.py` (claim/execute loop), `backend/services/adapter_errors.py` (if the hierarchy is not already consolidated for M3)
- Modify: `backend/services/scope_enforcement_middleware_v2.py` (remove the M2 admin-only rule for members who have an active credential, add the queue read route), `backend/services/live_trading_service_v2.py` (handle the new adapter error hierarchy), `backend/services/live_order_state_service_v2.py` (grow `create_order(..., order_id: str)` so the queue's pre-allocated id becomes the order row id; duplicate ids error), `backend/services/live_readonly_service_v2.py` (take an adapter from `CredentialLoaderV2.adapter_for(caller)`), `backend/api_routes_v3.py` (POST → 202 + request id; new poll route), `backend/services/unknown_order_resolver_v2.py` (APPROVED-orphan sweep), `backend/services/ccxt_adapter_v2.py` (post-send timeout mapping), `backend/worker.py` (run the queue loop and the orphan sweep)
- Test: rewrite `test_operator_key_routes_admin_only.py` into `test_live_routes_per_member.py`; new `test_live_request_queue.py`, `test_live_request_worker.py`, `test_approved_orphan_resolver.py`, `test_ccxt_create_market_order_bound.py`

**Interfaces (`live_requests` document):**
- `id` (uuid4, string), `user_id`, `kind` (`"place_market_buy"` | `"place_market_sell"` | `"preview"`), `params` (never carries secrets; the member's adapter is looked up at claim time via `CredentialLoaderV2`, not referenced by key id in `params`)
- `idempotency_key` (string), `client_order_id` (uuid4, generated and persisted at enqueue so a duplicate enqueue reuses the same order id)
- `state` ∈ `queued | claimed | done | failed`; `reason_code` on `failed`
- `live_order_id` **pre-allocated at claim time** (uuid4) by the claim CAS itself, and later passed into `LiveOrderStateServiceV2.create_order(... order_id=live_order_id)` so the queue row and the order row always share the same id. "`live_order_id` is null" therefore means **no order row was ever created**, exactly (owner 2026-12-21 blocker-fix: writing `live_order_id` only at `APPROVED` left a crash window between order-row creation and queue-row update in which `live_order_id` stayed null and a requeue would double-send)
- `claim: {token: uuid4, worker_id, lease_until}` written atomically by the claim CAS; `lease_until` uses DB server time (`$$NOW`)
- `created_at`, `updated_at`

**Indexes (added to `mongo_indexes_v2.py`):**
- `uniq_live_request_idempotency`: unique on `live_requests (user_id, idempotency_key)`. Same key + byte-identical `params` returns the original id; same key + different `params` returns 409 at enqueue
- `live_requests_claim_scan`: `(state, lease_until)` for the worker's claim scan
- `live_requests_poll`: `(user_id, id)` for the poll route
- Existing `uniq_live_order_transition_sequence` (unique on `live_order_transitions (order_id, sequence)`) is what makes the tombstone race deterministic — no new index needed there

**Claim and transition protocol:**
- Atomic claim: `find_one_and_update({_id: id, state: "queued"}, {$set: {state: "claimed", claim: {...}, live_order_id: <new uuid4>, updated_at: $$NOW}})` with a fresh `claim.token` AND a fresh `live_order_id`. The CAS writes `live_order_id` before the worker does any network I/O
- The worker passes the claim's `live_order_id` into `LiveOrderStateServiceV2.create_order(user_id, ..., order_id=live_order_id)`; that method creates the order row with that exact id or raises `LiveOrderIdAlreadyExists` **before** any adapter call, network I/O or further writes. The duplicate detection comes from the existing unique `(order_id, sequence)` index on `live_order_transitions` (the REQUESTED insert's sequence=1 row collides), so there is no second code path to keep in sync. Signature change folded into Task 10a Files: `create_order` grows an `order_id: str` parameter. Asserted by `test_create_order_with_existing_order_id_raises_before_any_io` (unit, no adapter dependency)
- Every transition thereafter is a CAS on `(_id, state, claim.token)`. A stale worker whose CAS fails must return immediately; it must not open an adapter, make any network call or write any order transition
- **Lease settings:** `lease_until = $$NOW + LIVE_REQUEST_LEASE_SECONDS`, minimum 90 s (`LIVE_REQUEST_LEASE_SECONDS >= 90` enforced at config load). The worker **renews** the lease every `LIVE_REQUEST_LEASE_SECONDS / 3` seconds while it is running, via a CAS `find_one_and_update({_id, state: "claimed", claim.token})` that pushes `lease_until` forward. A renewal CAS that fails means the sweep already stole the claim; the worker returns without any further I/O
- **Lease-budget guard before `create_order`:** before entering the adapter call, the worker checks `lease_until - $$NOW >= settings.LIVE_ORDER_TIMEOUT_SECONDS + 10 s` (post-send cap plus buffer). If the remaining lease is smaller, the worker fails the request `reason_code = "lease_budget_exhausted"` **without** calling `create_order` — a worker starved by a long check phase never hands the exchange an order it cannot bound. Asserted by `test_worker_refuses_create_order_when_lease_budget_insufficient`
- **Lease expiry handling** (`lease_until < $$NOW` while `state == "claimed"` and the holder is gone). **Tombstone is written only when the lease is truly expired.** The sweep first runs a CAS `find_one_and_update({_id, state: "claimed", lease_until: {$lt: $$NOW}, claim.token: <observed>})` that atomically flips the queue row into a `sweeping` pseudo-state; if the CAS fails (lease was renewed in the meantime, or the token was already rotated), the sweep returns without touching the order collection. Only after that CAS succeeds does the tombstone code path open. Asserted by `test_sweep_does_not_touch_healthy_claim`. After the atomic latch, the sweep **cannot** decide safety by probing the order collection alone — a slow worker may still call `create_order(order_id = old_live_order_id)` moments after the sweep probes. To close that race, the sweep **writes a tombstone for the old `live_order_id` itself**, then branches on the outcome:
  1. Sweep calls `LiveOrderStateServiceV2.create_order(user_id, ..., order_id = old_live_order_id, initial_state = REQUESTED)` and then immediately transitions `REQUESTED → FAILED` with metadata `{reason: "abandoned_by_sweep", sweeper: <sweep_id>}`. Both operations run under the member's `live_limits:{user_id}` lock. The unique `(order_id, sequence)` index on the transitions log is what makes this atomic across writers
  2. If the tombstone `create_order` **succeeds** (sweep wins the race): the slow original worker's later `create_order(order_id = old_live_order_id)` **must** fail on duplicate-id — the service catches that duplicate, raises `LiveOrderIdAlreadyExists`, and the worker aborts **before any adapter call or network I/O**. Sweep then safely requeues the request (`state = queued`, new claim will mint a fresh `live_order_id`)
  3. If the tombstone `create_order` **fails on duplicate-id** (slow worker wins the race): the order row already exists for `old_live_order_id`, so the original worker did reach `create_order` and may have sent. The sweep takes the `worker_lost` path: request ends `state = failed`, `reason_code = "worker_lost"`, never re-run; the pre-APPROVED orphan sweep (new, below) and the APPROVED-orphan sweep + resolver own the order from here
  - Covered by `test_slow_worker_create_order_after_sweep_tombstone_aborts_before_send` (sweep-wins branch) and `test_sweep_loses_race_takes_worker_lost_path` (worker-wins branch)
- At most one in-flight request per member: the claim scan selects `(user_id, state: "queued")` with a per-member cursor; if that member has any `claimed` request, skip

**Worker check order after claim (before any I/O):**
1. `settings.LIVE_TRADING_ENABLED` and `LiveTradingGateV2` approval (same as today's manual route)
2. `COINBASE_LIVE_ORDER_KILL_SWITCH` env kill switch (default ON). Enforced here in the shared member live-submit path rather than only inside the old operator adapter, so the switch covers per-member orders from the first day of 10a. `state = failed`, `reason_code = "kill_switch_on"`, zero adapter calls. Asserted by `test_member_live_order_refused_when_kill_switch_on`. Task 12 Step 1 later confirms that nothing else depended on the old adapter's local read of this env var
3. Global halt lookup (fail closed on Mongo error)
4. Member halt lookup (fail closed)
5. Adapter has a name: `CredentialLoaderV2.adapter_for(user_id)` returns an adapter whose `adapter_name` is a non-empty string; otherwise set `state = failed`, `reason_code = "adapter_name_missing"`, zero adapter calls (Batch C gate minor m1)
6. `NoActiveCredential` (raised by the credential loader): `state = failed`, `reason_code = "no_active_credential"`, zero adapter calls — asserted by a dedicated test
7. Only then enter the existing live order flow under the member's `live_limits:{user_id}` lock (Task 2)

**Adapter error hierarchy wired into `LiveTradingServiceV2`:**
- Member adapters expose `create_market_order(symbol, side, size, client_order_id) -> OrderResult`
- `AdapterUnknownOutcome` (pre- or post-send): call `_record_unknown_outcome` — create the unknown-outcome halt *first*, then transition `APPROVED → SUBMIT_UNKNOWN` (allowed by the existing enum, line 49/51 of `live_order_state_service_v2.py`)
- `AdapterAuthErrorAfterSend` (Batch B carry): handled as `AdapterUnknownOutcome` for order-state purposes *and* fires the credential suspension path even when the breaker is holding. The held-path `NoActiveCredential` from a concurrent sweep is caught and surfaced as `reason_code = "no_active_credential"` (Batch B gate deferred minor)
- `AdapterAuthError` (pre-send) → `state = failed`, `reason_code = "auth_rejected"`, no order written
- `AdapterUnavailable` (pre-send) → `state = failed`, `reason_code = "exchange_unavailable"`
- `AdapterError` (pre-send) → `state = failed`, `reason_code = "exchange_error"`
- **Never retry `create_order` at any layer**: the worker calls it exactly once per request; a `TimeoutError` or any adapter exception is the final outcome for that request. Asserted by `test_create_order_never_retried`

**Timeout structure inside `CcxtAdapterV2.create_market_order`:**
- `load_markets` keeps its own pre-send 10 s ccxt timeout (pre-send failure = nothing sent)
- Wrap the post-send block (the `create_order` call itself and the response parse) with `async with asyncio.timeout(min(settings.LIVE_ORDER_TIMEOUT_SECONDS, 30)):` **inside** the adapter; map `TimeoutError` to `AdapterUnknownOutcome` right there
- **Do not use an outer `wait_for`.** An outer `wait_for` raises `CancelledError` inside the adapter, which `except Exception` does not catch and which bypasses the unknown-outcome mapping
- Budget invariant: the post-send budget plus the pre-send `load_markets` (10 s) stays under ~40 s so at least 20 s of the member's 60 s `live_limits` lock remain for fill booking
- `LIVE_ORDER_TIMEOUT_SECONDS` is capped at 30 at config load; a value above 30 fails startup (Batch A gate carry + Batch C gate m3)

**Pre-APPROVED orphan sweep (new, owner 2026-12-21 blocker-fix).** The service's pre-send sequence is `create_order` (→ `REQUESTED`) → gate check (→ `GATE_CHECKED`) → risk check (→ `RISK_CHECKED`) → approval (→ `APPROVED`) → pre-submit check → send. A crash **before** `APPROVED` leaves an order stuck in `REQUESTED`, `GATE_CHECKED` or `RISK_CHECKED` with a `client_order_id`; nothing was ever sent, but the row blocks the member's live limits forever. The APPROVED-orphan sweep below does **not** cover this; that is what this sweep is for. In the resolver:
- Treat any non-dry-run order in state `REQUESTED`, `GATE_CHECKED` or `RISK_CHECKED` with **a live-request queue row** (`live_order_id` is the queue row's pre-allocated id) and no transition for > `APPROVED_ORPHAN_SECONDS` (default 120) as abandoned pre-send
- Transition the order to `FAILED` with metadata `{reason: "abandoned_before_send", sweeper: <sweep_id>}`. Safe to fail terminal: nothing was sent to the exchange because the send only happens between `APPROVED` and `SUBMITTED`
- **Scope guard:** sweep only when a `live_requests` row with matching `live_order_id` exists (i.e. the order was created by the queue worker). Do **not** sweep `APPROVAL_REQUIRED` orders — those are legitimately waiting on a human and were not necessarily queue-created. Also do not sweep orders without a queue-request row (future non-queue paths). Asserted by `test_manual_order_waiting_for_approval_is_not_swept` and `test_pre_send_sweep_requires_queue_request_row`
- **Live-lease guard (owner 2026-12-21 blocker-fix).** The sweep **skips** any pre-send order whose `live_requests` row is still `state == "claimed"` with `lease_until > $$NOW` — a slow but healthy worker is holding that lease and may yet transition the order to `APPROVED`. Only after the lease expires (or the queue row has reached a terminal state) may the sweep touch the order. Asserted by `test_pre_send_sweep_skips_order_with_live_lease`
- **Post-sweep worker abort.** `FAILED` is a terminal state in the order-state enum (no transitions out), so a slow worker that returns and tries `FAILED → GATE_CHECKED` / `FAILED → APPROVED` after the sweep is rejected by `LiveOrderStateServiceV2.transition` itself. The worker must treat that rejection as the final outcome and **abort before any adapter call**. Asserted by `test_pre_send_sweep_then_slow_worker_approve_aborts_before_send`
- The sweep also releases the queue request if still `claimed` (same CAS as the tombstone branch above)
- Asserted by `test_stale_pre_send_order_fails_and_unblocks_member` (one test case per pre-send state: REQUESTED, GATE_CHECKED, RISK_CHECKED — each asserts the order ends `FAILED/abandoned_before_send`, member unblocked, zero adapter calls ever made)

**APPROVED-orphan sweep (owner-identified gap, covers send-may-have-happened window).** Between `APPROVED` and `SUBMIT_UNKNOWN`/`SUBMITTED`, a crash or redeploy after send leaves the order stuck in `APPROVED` with a `client_order_id`, which blocks the member's live limits forever and is invisible to today's unknown-order resolver (which scans `SUBMIT_UNKNOWN`). In the resolver:
- Treat any non-dry-run order in state `APPROVED` with a `client_order_id` and no transition for > 120 s (configurable `APPROVED_ORPHAN_SECONDS`, default 120) as unknown — **send may have happened**, so we cannot fail terminal
- Create the unknown-outcome halt, transition `APPROVED → SUBMIT_UNKNOWN` (allowed by the enum), alert the member and admins, then the normal resolve path applies on the next pass
- Asserted end-to-end by `test_approved_orphan_becomes_unknown_and_blocks_then_resolves`: crash is injected between adapter send and `_record_unknown_outcome`; after `APPROVED_ORPHAN_SECONDS` the resolver halts the member, and once a trade appears via `fetch_order_by_client_id` the order resolves

**Poll route `GET /api/live-trading/requests/{id}`:**
- Scope-enforced to the owner: a request whose `user_id` is not the caller returns 404 (never 403, to avoid leaking existence); admins can read any
- Response fields only: `{id, kind, state, reason_code (nullable), live_order_id (nullable), order_state (nullable, projected from the transitions log), created_at, updated_at}`. Never `claim`, never credential refs, never raw exchange text
- Reuses the existing `rate_limit_v2` with the same bucket as other live routes
- Reuses the existing live-route error redaction

**Carries folded in (named for the reviewer):** Batch B gate carry (AdapterAuthErrorAfterSend live wiring + held-path NoActiveCredential), Batch C gate m1 (adapter_name begin check), Batch C gate m3 (ccxt create_market_order bounded), Task 3 M4 (held-path data).

**Test fidelity note (owner, 2026-12-21).** The FakeDB used in unit tests supports only `$set`, `$inc`, `$setOnInsert`, `$unset` and `$addToSet`. It has **no** `$$NOW` pipeline updates and **no** real atomicity, so claim/CAS semantics can appear safe on a fake that happens to serialize everything. The CI `backend-tests` job already starts a `mongo:7` service; add real-Mongo tests there for every atomicity claim. **Skip condition (strict):** a real-Mongo test skips **only** when `MONGO_URL` is unset AND `CI` is unset. In CI (`CI=true`, which GitHub Actions sets on every job), a missing or unreachable `MONGO_URL` must **fail** the test, not skip it — this prevents a silent Mongo outage or a renamed env var from hiding the queue's safety tests forever. Asserted by `test_mongo_tests_do_not_skip_in_ci` (a meta-test: temporarily unset `MONGO_URL` with `CI=true` and confirm the shared `mongo_fixture` raises rather than skipping).

**Real-Mongo fixture spec (owner, 2026-12-21).** The shared `mongo_fixture` (module-scoped, in `backend/tests/conftest.py` or a dedicated `mongo_conftest.py`):
- Constructs a `MongoClient` with `serverSelectionTimeoutMS=2000` and immediately calls `client.admin.command("ping")`. An unreachable `MONGO_URL` therefore fails fast within 2 s rather than hanging the whole suite
- Uses its own throwaway database name `trading_bot_test_<uuid4_hex[:8]>` per module — **never** `trading_bot_ci` (the CI job's app database), so real-Mongo tests cannot clobber data the backend-tests job also uses
- **Runs the app's index creation on the throwaway database.** The fixture calls the same code path `mongo_indexes_v2.py` uses (either imports `MongoIndexesV2(db).ensure(...)` directly, or runs the `ensure_indexes` entrypoint the backend calls on startup) against the throwaway db. Without this the unique `(order_id, sequence)` index does not exist and the tombstone-race tests would pass vacuously for the wrong reason
- Drops the throwaway database on fixture teardown (`client.drop_database(db_name)`), and drops it again in a best-effort `atexit` handler so an aborted test run does not leak databases
- Returns both the client and the database handle; tests use the handle directly and never reach into the app's default db name
- Covered by `test_mongo_tests_do_not_skip_in_ci` (asserts raise instead of skip in CI, and asserts the db name is not `trading_bot_ci`) and by `test_mongo_fixture_creates_required_unique_indexes` (lists `uniq_live_order_transition_sequence` on `live_order_transitions` and `uniq_live_request_idempotency` on `live_requests` and asserts each is present AND marked `unique`)

The claim/lease logic must work identically on real Mongo and the fake without changing production semantics.

- [ ] **Step 1: Write the tests (red first).** Unit-level (FakeDB):
  - `test_member_live_preview_uses_their_own_adapter`
  - `test_member_without_an_active_key_gets_409`
  - `test_queued_order_is_placed_by_the_worker_with_limits_applied`
  - `test_member_cannot_read_another_members_live_request` (isolation suite also classifies)
  - `test_queued_order_rejected_on_held_auth_error`
  - `test_no_active_credential_rejects_with_zero_adapter_calls`
  - `test_create_market_order_bounded_under_the_lock` (asserts BOTH the time bound AND `TimeoutError → AdapterUnknownOutcome → SUBMIT_UNKNOWN + halt`)
  - `test_create_order_never_retried` (asserts one adapter call on timeout)
  - `test_stale_worker_cannot_submit_after_lease_loss`
  - `test_two_workers_one_request_single_send`
  - `test_duplicate_idempotency_key_same_and_different_params`
  - `test_poll_other_users_request_is_404`
  - `test_live_order_refused_when_adapter_has_no_name`
  - `test_member_live_order_refused_when_kill_switch_on` (env kill switch, check 2)
  - `test_halt_rechecked_at_claim` (global and member halt, check 3-4; replaces the ambiguous `test_kill_switch_and_halt_rechecked_at_claim`)
  - `test_lease_expiry_with_order_row_never_requeues` (lease expires while an order row exists for the queue's `live_order_id`; request ends `failed`/`worker_lost`, zero requeues, orphan sweep owns the order)
  - `test_requeued_request_creates_at_most_one_order` (lease expires with no order row for `live_order_id`; the requeue runs the claim CAS again, mints a fresh `live_order_id`, and a second worker produces exactly one order row)
  - `test_crash_between_order_row_and_approved_never_requeues` (fault-injection: worker crashes after `create_order` returns but before any `APPROVED` transition; order row exists in a pre-send state (REQUESTED / GATE_CHECKED / RISK_CHECKED) for the pre-allocated `live_order_id`; sweep's tombstone `create_order` fails on duplicate-id so it takes the `worker_lost` path; the request ends `failed`/`worker_lost`; the **pre-APPROVED orphan sweep** then flips the order to `FAILED/abandoned_before_send` after `APPROVED_ORPHAN_SECONDS`. Zero requeue, zero `create_order` on the exchange, zero double send)
  - `test_approved_orphan_becomes_unknown_and_blocks_then_resolves` (crash injected between `create_order` return and `_record_unknown_outcome`)
  - `test_orphan_sweep_racing_a_live_worker_does_not_double_send` (the sweep flips `APPROVED → SUBMIT_UNKNOWN` while a slow live worker is still sending; the worker's later transition fails closed, the resolver's lookup resolves the order, `create_order` was called exactly once)
  - `test_stale_pre_send_order_fails_and_unblocks_member` (parametrized over `REQUESTED`, `GATE_CHECKED`, `RISK_CHECKED`: each ends `FAILED/abandoned_before_send` after `APPROVED_ORPHAN_SECONDS`, member unblocked, zero adapter `create_order` calls)
  - `test_manual_order_waiting_for_approval_is_not_swept` (an `APPROVAL_REQUIRED` order without a `live_requests` row is older than `APPROVED_ORPHAN_SECONDS` but the sweep leaves it untouched)
  - `test_pre_send_sweep_requires_queue_request_row` (a non-queue pre-send order is not swept even past `APPROVED_ORPHAN_SECONDS`)
  - `test_worker_refuses_create_order_when_lease_budget_insufficient` (lease remaining < `LIVE_ORDER_TIMEOUT_SECONDS + 10 s`; worker fails the request `lease_budget_exhausted`, zero adapter calls)
  - `test_worker_renews_lease_while_running` (frozen slow-check phase; worker's renewal CAS pushes `lease_until` forward so the sweep does not steal the claim)
  - `test_create_order_with_existing_order_id_raises_before_any_io` (`create_order(order_id=<existing>)` raises `LiveOrderIdAlreadyExists`; no adapter instantiated, no second `live_order_transitions` row written)
  - `test_pre_send_sweep_skips_order_with_live_lease` (pre-send order older than `APPROVED_ORPHAN_SECONDS` but its queue row is `claimed` with `lease_until > $$NOW`; the sweep leaves the order untouched; no `abandoned_before_send` transition)
  - `test_pre_send_sweep_then_slow_worker_approve_aborts_before_send` (pre-send sweep flips the order to `FAILED/abandoned_before_send`; the slow worker returns and tries to transition `FAILED → GATE_CHECKED`/`FAILED → APPROVED`; the state service rejects the transition, the worker aborts, zero adapter `create_order` calls ever made)
  - `test_sweep_does_not_touch_healthy_claim` (queue row with `lease_until > $$NOW`; the sweep's claim-latch CAS returns null; no tombstone insert is attempted; the order collection is untouched)
  - **Fault-injection tests** stating the expected end state for a crash at each of: enqueue → claim (expected: `state=queued`, no order row); claim CAS → `create_order` (expected: queue row has `live_order_id` but no order row exists for it; lease expiry's tombstone `create_order` **succeeds**, order row ends `FAILED/abandoned_by_sweep`, request requeues, claim mints a new `live_order_id`, next worker sends exactly once; if the slow original worker later tries `create_order(order_id = old_id)` it aborts on duplicate-id before any adapter call); `create_order` → APPROVED (expected: order row exists in `REQUESTED`/`GATE_CHECKED`/`RISK_CHECKED` for `live_order_id`; sweep's tombstone fails on duplicate-id; request ends `failed`/`worker_lost`; **pre-APPROVED orphan sweep** flips the order to `FAILED/abandoned_before_send` after `APPROVED_ORPHAN_SECONDS`; **no send ever happened**); APPROVED → send (expected: order row in `APPROVED`; `worker_lost` path; APPROVED-orphan sweep flips to `SUBMIT_UNKNOWN` after `APPROVED_ORPHAN_SECONDS`, resolver completes via client-order-id lookup); send → booking (expected: same as APPROVED → send)
- [ ] **Step 2: Real-Mongo tests on the CI `mongo:7` service** (skip only when `MONGO_URL` AND `CI` are both unset; in CI a missing or unreachable Mongo **fails** the test):
  - `test_two_concurrent_claims_exactly_one_winner_mongo` (two workers call the claim CAS on the same queued row; exactly one wins, the loser's CAS fails cleanly without touching the network)
  - `test_stale_claim_token_cas_fails_mongo` (a worker whose `claim.token` was rotated by a lease-expiry sweep cannot transition the row)
  - `test_two_workers_one_request_single_send_mongo` (end-to-end: two workers race on one queued request; exactly one `create_order` call is observed)
  - `test_slow_worker_create_order_after_sweep_tombstone_aborts_before_send_mongo` (sweep's tombstone `create_order(order_id = old_id)` wins the race; the original slow worker's later `create_order(order_id = old_id)` fails on duplicate-id (unique `(order_id, sequence)` index) and the worker aborts before any adapter call)
  - `test_sweep_loses_race_takes_worker_lost_path_mongo` (original worker's `create_order(order_id = old_id)` wins the race; the sweep's tombstone fails on duplicate-id and the sweep marks the request `failed/worker_lost` instead of requeuing)
  - `test_concurrent_enqueue_same_idempotency_key_one_row_mongo` (N concurrent enqueues with identical `(user_id, idempotency_key)` and identical `params`; the unique `uniq_live_request_idempotency` index guarantees exactly one row is inserted; every other enqueue returns the original id, zero `pymongo.errors.DuplicateKeyError` leaks past the service)
  - `test_lease_renewal_cas_mongo` (worker's renewal CAS uses an aggregation-pipeline update with `$$NOW` to push `lease_until` forward; a stale `claim.token` CAS fails cleanly; a fresh `claim.token` CAS succeeds and the renewed `lease_until` is monotonically greater)
  - `test_tombstone_shares_client_order_id_without_collision_mongo` (sweep writes a tombstone order for `old_live_order_id` with the request's `client_order_id`; the next claim mints a new `live_order_id` and a real order is created reusing the same `client_order_id`; both rows coexist; the APPROVED/SUBMIT_UNKNOWN resolver's `fetch_order_by_client_id` lookups ignore the FAILED tombstone and act only on the live order)
  - `test_mongo_fixture_creates_required_unique_indexes` (fixture setup followed by `list_indexes()` on `live_order_transitions` and `live_requests`; `uniq_live_order_transition_sequence` AND `uniq_live_request_idempotency` must exist and be marked `unique`; db name must not be `trading_bot_ci`)
  - `test_mongo_tests_do_not_skip_in_ci` (meta-test that temporarily unsets `MONGO_URL` with `CI=true` and confirms the shared `mongo_fixture` raises instead of calling `pytest.skip`)
- [ ] **Step 3:** Push the red tests alone, link the failing CI run id.
- [ ] **Step 4:** Implement. Push, confirm green, and commit `feat: live routes act on the caller's own key through a queued worker (M3 task 10a)` with the `Failing first:` line.
- [ ] **Step 5: Review gate for Task 10a.** Stop. Owner approves before Task 10b.

**Carry absorbed (owner 2026-12-21, from T7-m6):** add an overall time bound on the startup resolver pass (the APPROVED-orphan sweep adds work to that same pass). Covered in the resolver changes above; the bound is `settings.RESOLVER_STARTUP_BUDGET_SECONDS` (default 120), after which remaining orders stay in their current state for the next pass. Asserted by `test_resolver_startup_pass_is_bounded`.

### Task 10b: Admin resolve for stuck `coinbase_advanced` unknown orders

**Scope rule.** No new order state is introduced. The gate did not pin `stuck_unknown_resolved_rejected`; per the owner's pre-authorized fallback, the resolve is a transition `SUBMIT_UNKNOWN → FAILED` with metadata `{resolution: "admin_attested_not_placed", actor, reason}`. The existing enum allows that transition (line 51 of `live_order_state_service_v2.py`).

**Files:**
- Modify: `backend/api_routes_v3.py` (add `POST /api/admin/live-requests/{id}/resolve`), `backend/services/unknown_order_resolver_v2.py` or a sibling service module (new `admin_resolve_stuck_unknown`), `backend/services/live_trading_service_v2.py` (post-resolve BUY scan helper), `backend/services/ccxt_adapter_v2.py` (new `fetch_my_trades(symbol, since)` method and its `MemberAdapter` counterpart)
- Test: `backend/tests/test_admin_resolve_stuck_unknown.py`, additions to `test_isolation_suite.py`

**Admin route `POST /api/admin/live-requests/{id}/resolve`:**
- Admin scope only, non-admin → 403
- Acts on the ORDER linked by the request's `live_order_id` through a service method that takes the member's `live_limits:{user_id}` lock — never transition outside that lock
- Preconditions, each returning 409 otherwise:
  - Order state is `SUBMIT_UNKNOWN`
  - Exchange is `coinbase_advanced` (Kraken resolves automatically; coinbase_exchange_v2 is retired in Task 12 and the operator will drain it first)
  - At least `settings.UNKNOWN_ORDER_GRACE_SECONDS` (15 min today) since the `SUBMIT_UNKNOWN` transition's `created_at` — the same `_grace_over` clock the resolver uses
- Body shape: `{reason: str (1..500), operator_checked_exchange: bool (must be true)}`. Empty `reason` or missing attestation → 422
- Effect: transition `SUBMIT_UNKNOWN → FAILED` with metadata `{resolution: "admin_attested_not_placed", actor, reason}`. Compare-and-set on the transitions log's `(order_id, sequence)` so a concurrent second resolve is 409
- `create_order` is **never** re-sent (asserted by `test_resolve_zero_create_calls`)
- Audit row on the admin-visible log collection: `{actor, request_id, order_id, previous_state, new_state, reason, client_ip, attestation}`. The `reason` text never flows into alerts or external logs
- Alerts fire AFTER the commit of the transition; a failing alert never rolls back the resolve (critical member + admin alert that the stuck unknown was admin-attested as not placed)

**Post-resolve BUY safety scan.** Task 8 treats `exchange_balance > ledger` as external balance (allowed), so an unbooked filled BUY would stay invisible. After a resolve on a `place_market_buy` request:
- Worker performs **one** bounded `fetch_my_trades(symbol, since = unknown_at - 5 min)` through the member's adapter
- Any trade returned on that symbol and side (`buy`) not already present in the live book → write a `reconciliation_required` requirement + a member halt `reason="unrecorded_trade"` + critical admin alert
- Release the member's unknown-outcome halt **only** when the scan is clean; otherwise the halt stays and the admin must triage the requirement
- `fetch_my_trades` is bounded by the adapter's post-send timeout (same budget as `create_market_order`)

- [ ] **Step 1: Write the tests (red first).**
  - `test_stuck_unknown_admin_resolve_only_after_15_min` (frozen clock 14:59 → 409, 15:01 → 200)
  - `test_resolve_on_non_unknown_state_is_409`
  - `test_resolve_on_non_coinbase_advanced_exchange_is_409`
  - `test_resolve_twice_is_409`
  - `test_resolve_without_attestation_is_422`
  - `test_resolve_with_empty_reason_is_422`
  - `test_resolve_by_non_admin_is_403`
  - `test_resolve_zero_create_calls`
  - `test_unrecorded_filled_buy_after_resolve_halts_the_member`
  - `test_clean_scan_releases_the_unknown_halt`
  - `test_alert_failure_does_not_roll_back_the_resolve`
- [ ] **Step 2:** Push the red tests, link the failing CI run id, implement, commit `feat: admin resolve for stuck coinbase_advanced unknown orders with post-resolve BUY scan (M3 task 10b)` with the `Failing first:` line.
- [ ] **Step 3: Review gate for Task 10b.** Stop. Owner approves before Task 11.

**Carry absorbed (owner 2026-12-21, from T8-m5):** the Task 8 requirement reason "reconcile before release" is now enforced here — the unknown-outcome halt is released **only** when the post-resolve BUY scan is clean (above). Asserted by `test_clean_scan_releases_the_unknown_halt` and by the halt-stays-on-unrecorded case.

### Task 11: Market data moves to the adapter

**Files:**
- Modify: `backend/services/market_data_service.py` (the `live` source reads tickers and candles through a public, keyless `CcxtAdapterV2`), `backend/services/bot_engine.py` (message hygiene), `backend/worker.py` + `backend/services/bot_manager.py` (startup budget check)
- Test: `backend/tests/test_market_data_via_adapter.py`

**Assumption pinned in the plan:** market data comes from one public exchange (the operator's chosen venue, default Coinbase Advanced) while execution happens on each member's own exchange. The two can diverge; the live-order side is still priced by the member's own exchange bid/ask inside the live path.

**Shared adapter model.** One shared public keyless `CcxtAdapterV2` per public-exchange data source (not one per member). `enableRateLimit` already on, `load_markets` cached. Each symbol is fetched once per cycle and the result is shared across every bot that subscribes to it. `simulated` and `replay` sources are unchanged; candles seen on the `live` source are still stored for replay.

**Concurrency and budget.** All symbols in one cycle are fetched concurrently (`asyncio.gather`). Per-symbol timeout = `min(settings.MARKET_DATA_TIMEOUT_SECONDS, remaining_cycle_budget)`. Combined market-data budget inside a cycle = `CYCLE_TIMEOUT_SECONDS - 5` (5 s reserved for the order path). `MARKET_DATA_TIMEOUT_SECONDS` is 1..120 (default 10). On budget exhaustion the engine emits `market_data_failed`, skips the cycle and **never trades on stale data** — asserted. At worker and bot-manager startup, fail fast if `MARKET_DATA_TIMEOUT_SECONDS > CYCLE_TIMEOUT_SECONDS - 5` (Batch C gate m6).

**Data hygiene (safety-adjacent; stricter):**
- Closed-candle-only is already implemented; keep it and add a regression test
- Staleness check: reject a candle whose timestamp is older than the configured max staleness; skip the cycle on reject
- Reject `NaN`, zero and negative prices; skip the cycle on reject
- Price-jump guard: configurable `MARKET_DATA_MAX_JUMP_PCT` (default 25%); a tick whose price moves more than that from the last accepted value is rejected and the cycle is skipped
- `market_data_failed` logs ONLY the exception class name — not `str(exc)` and not the exception message (ccxt messages embed URLs and headers). Asserted by `test_market_data_failed_logs_class_name_only` (Batch C gate m4 + secrets constraint)

- [ ] **Step 1: Write the tests (red first).**
  - `test_live_source_reads_bid_and_ask_through_the_adapter`
  - `test_candles_seen_are_stored_for_replay`
  - `test_adapter_unavailable_raises_market_data_unavailable`
  - `test_market_data_failed_logs_class_name_only` (covers both `str(exc)` and the exception message path)
  - `test_combined_market_data_budget_within_cycle_timeout`
  - `test_symbols_fetched_concurrently`
  - `test_stale_or_insane_price_skips_cycle`
  - `test_closed_candle_only_regression`
  - `test_startup_fails_fast_if_market_data_timeout_too_large`
- [ ] **Step 2:** Implement. Push, confirm green, and commit `refactor: market data through a shared keyless adapter with a cycle budget (M3 task 11)` with the `Failing first:` line.
- [ ] **Step 3: Review gate for Task 11.** Stop. Owner approves before Task 12.

### Task 12: Remove the operator key, triage, open PR ready

Five steps in order. Each step is a separate commit.

**Step 1 — Kill-switch migration (safety prework).** `COINBASE_LIVE_ORDER_KILL_SWITCH` (default ON) is read today only inside the old hand-written `coinbase_live_execution_adapter_v2.py` and in readiness reports. If that adapter is deleted before the switch is relocated, every member's live orders would silently lose the operator kill switch.
- Enforce `COINBASE_LIVE_ORDER_KILL_SWITCH` in the shared member live-submit path (inside `LiveTradingServiceV2` before any adapter call), with `test_member_live_order_refused_when_kill_switch_on`
- Keep the env name (so Railway variables stay valid) and keep the CI env value (so lint/security job behaves the same)
- Commit: `feat: enforce COINBASE_LIVE_ORDER_KILL_SWITCH in the shared member live submit path (M3 task 12 step 1)`

**Step 2 — Importer cleanup and constant relocation.** Before deleting `coinbase_live_execution_adapter_v2.py`:
- Clean these non-test importers: `backend/worker.py`, `backend/api_routes_v3.py`, `backend/services/live_trading_service_v2.py`, `backend/services/live_readonly_service_v2.py`, `backend/services/live_balance_reconciler_v2.py`, `backend/services/manual_live_pilot_readiness_service_v2.py`, `backend/services/coinbase_readonly_adapter_v2.py` (which also reads `COINBASE_EXCHANGE_*` straight from `os.environ`), `backend/services/secret_hardening_service_v2.py`, `backend/services/settings_v2.py`
- Clean the 9 test files that import it (move to the `MemberAdapter` protocol)
- Move constants `OPERATOR_EXCHANGE` / `LEGACY_ORDER_EXCHANGE` (value `"coinbase_exchange_v2"`) out of the adapter into a neutral module (`backend/services/live_order_exchanges.py`) so the resolver's legacy branch keeps its name after deletion
- Legacy-order check (RUNBOOK): write a MongoDB query that returns any order with `exchange == "coinbase_exchange_v2"` (or missing) in a non-terminal state (not `FILLED`, `REJECTED`, `FAILED`, `CANCELED`) into `docs/OPERATIONS_RUNBOOK.md`; Task 12 requires this to return zero before the next step (owner runs it against production)
- Commit: `refactor: move operator-exchange constants and clean legacy importers (M3 task 12 step 2)`

**Step 3 — Delete the operator key path.** Only after Steps 1 and 2 are merged on this branch:
- Remove `COINBASE_EXCHANGE_*` from `backend/services/settings_v2.py`, `.env.example`, `docs/CONFIGURATION.md`, `docs/DEPLOY_RAILWAY.md`
- Startup emits a `WARNING: COINBASE_EXCHANGE_* is set but no longer used; remove from Railway dashboard and revoke the key at Coinbase` if any variable is still in the environment
- Delete `coinbase_live_execution_adapter_v2.py` and `coinbase_readonly_adapter_v2.py` once nothing imports them; run the import validation test
- `docs/CONFIGURATION.md` "Upgrading to M3" names both steps: remove the Railway variables AND revoke the old operator key at Coinbase
- Commit: `feat: remove the operator Coinbase key and its hand-written adapters (M3 task 12 step 3)`

**Step 4 — Deferred-minor triage (one fix pass only).** The full backlog is below with the controller's proposed triage. Owner vetoes individual rows before the fix pass. "Safety-adjacent" = order placement, credentials, halts, secret logging, money math. Default: safety-adjacent fix now; everything else defer to M4.

**Re-evaluate the table after Step 3 lands.** Task 12 Step 3 deletes `coinbase_live_execution_adapter_v2.py` and `coinbase_readonly_adapter_v2.py`. Before the Step 4 fix pass opens, walk the table row by row and drop any row whose code no longer exists — in particular T7-m8 (operator fill `filled_at` lives in the deleted operator adapter) and, pending the Step 2 cleanup diff, probably T3-m5 (raw old-adapter HTTP body text in the new `logger.exception` calls that Step 2 removes). A row only stays if its symptom survives Step 3.

The controller's proposed triage (owner, please veto or confirm each row before Step 4 opens):

| Id | From | Finding (one line) | Safety-adjacent | Proposed |
| --- | --- | --- | --- | --- |
| T1-m1 | Task 1 | `reconcile(book=live)` compares to paper read models; `rebuild_from_ledger(book=live)` defaults to 10,000 phantom cash | Yes (money math) | Fix now |
| T1-m2 | Task 1 | Live-readonly snapshot still rebuilds paper | No | Defer |
| T1-m3 | Task 1 | No test for a legacy pre-books entry read by paper rebuild/list/reconcile | No | Defer |
| T1-m4 | Task 1 | Recorder `_validate` raises untested | No | Defer |
| T1-m7 | Task 1 | `skip_existing` trusts a duplicate without comparing stored units/price | Yes (money math) | Fix now |
| T1-m8 | Task 1 | `ExchangeFill.fee_usd` holds fee in `fee_currency`; misleading name for Task 3 adapters | No | Defer |
| T1-m9 | Task 1 | `live_position` / `symbol_entries` not exercised under `BookCheckingCollection` | No | Defer |
| T1-m10 | Task 1 | Exchange name comes from a fallback chain; pin to adapter name | Yes (order routing) | Fix now |
| T1-m11 | Task 1 | `SELL_FILL` `base_units` includes base-currency fee coins (consistent with `base_delta`) | No | Defer (documented) |
| T2-m1 | Task 2 | Partially filled open order's unfilled remainder drops out of pending notional/exposure; masked by `LIVE_MAX_OPEN_ORDERS=1` | Yes (limits) | Fix now |
| T2-m2 | Task 2 | R6 scan reads the member's whole fill history every check, unbounded | No (perf) | Defer |
| T2-m3 | Task 2 | Lock token is acquisition timestamp; use uuid4 | Yes (concurrency) | Fix now |
| T2-m4 | Task 2 | `datetime.now(UTC)` hard-coded in `_live_limits_check`; inject clock | No | Defer |
| T2-m5 | Task 2 | `LiveFillRecorderV2._position_from` private static used cross-module | No | Defer |
| T2-m6 | Task 2 | Raw exception text in audit/alert details | Yes (secrets) | Fix now |
| T2-m7 | Task 2 | Member cannot clear a lowered limit back to operator cap; null ignored | No | Defer |
| T2-m8 | Task 2 | Default `exchange_bid` path untested | No | Defer |
| T3-m5 | Task 3 | New `logger.exception` calls log raw old-adapter HTTP body text | Yes (secrets) | Fix now |
| T3-m7 | Task 3 | Status-mapping tests thin (canceled/expired/rejected, mismatched clientOrderId, duplicate ids) | No | Defer |
| T3-m8 | Task 3 | `ExchangeAdapter` protocol omits `adapter_name` | Yes (routing) | Fix now (covered by Task 10a step 4) |
| T4-m1 | Task 4 | `CcxtAdapterV2` construction error could echo key text; worker must wrap factory errors | Yes (secrets) | Fix now |
| T5-m1 | Task 5 | Checker-side exceptions all count as `unavailable` and end in suspension (stricter); other T5 M1-M9 polish | Partial | Keep the fail-closed suspension; only add a distinct `checker_error` alert that fires when the suspension reason is an unexpected checker-side exception (so operators can tell checker bugs from real exchange outages). Defer the rest |
| T6-m2 | Task 6 | M2 capacity CRITICAL log repeats every 5 s poll | No | Defer |
| T6-m4 | Task 6 | Member alert text "Check your exchange key" for `not_paper` / `credential_check_unavailable` | No (copy) | Defer |
| T6-m6 | Task 6 | Zero price now alerts instead of 0.0 | No (log shape) | Defer (document) |
| T6-r1 | Task 6 rereview 1 | Outer cancellation swallowed while awaiting the keepalive | Yes (concurrency) | Fix now |
| T6-r1b | Task 6 rereview 1 | `acquire_and_start` fallback does not release a crashed bot's lease when restarting | Yes (concurrency) | Fix now |
| T6-r3 | Task 6 rereview 3 | Cancellation during `engine.stop()` leaves that engine removed from `bot_engines` so a retried stop skips it | Yes (concurrency) | Fix now |
| T7-m3 | Task 7 | `"failed" → rejected` only adapter-tested | No (coverage) | Defer |
| T7-m5 | Task 7 | Admin lookup query duplicated in three places | No | Defer |
| T7-m7 | Task 7 | `live_trading_service_v2.py` > 215 lines added | No (size) | Defer |
| T7-m8 | Task 7 | Operator fill `filled_at` falls back to `now()` | Yes (audit) | Fix now |
| T8-m1 | Task 8 | The 45 s budget bounds the lookup, not bookings under the lock (needs >15 s Mongo stall) | Yes (safety) | Fix now |
| T8-m2 | Task 8 | Lock hold scales with members on the operator group | Yes (safety) | Fix now |
| T8-m3 | Task 8 | An unbooked filled unknown sell causes a false gap halt (stricter) | Yes (safety, stricter) | Defer (document) |
| T8-m4 | Task 8 | Operator-credential-less deployments alert hourly forever | No | Defer (document, the operator key is gone after Task 12 anyway) |
| T8-m6 | Task 8 | Book re-read limited to locked members (a member first booking mid-check waits one run) | No | Defer |
| T8-m7 | Task 8 | Fixture fidelity | No | Defer |
| T8-m8 | Task 8 | `live_trading_service_v2.py` ~879 lines | No (size) | Defer |
| T9-m1 | Task 9 | No paper limit caps repeat buys or trades per day — **owner-approved defer to M4** | n/a | Defer to M4 (first carry-over) |
| T9-m2 | Task 9 | A cycle timing out between fill and booking leaves paper exposure understated | Yes (safety, paper) | Fix now |
| T9-m3 | Task 9 | Un-reconciled live case (runaway capped at 1 order) is untested | No (coverage) | Defer |
| T9-m4 | Task 9 | Halt check runs before the lock (one paper order can slip in a short gap) | Yes (paper safety) | Fix now |
| T9-m5 | Task 9 | Test structure: cross-file import, wall-clock waits, no halt created mid-run | No | Defer |
| BC-m2 | Batch C gate | Embedded `BotManager` (`RUNTIME_ROLE=all` or debug) runs neither the resolver nor the reconciler | Yes (deploy safety) | Fix now: refuse live order handling entirely when `RUNTIME_ROLE=all` (the live submit path rejects with a clear `runtime_role_invalid_for_live` error and the worker startup refuses to come up in that mode if `LIVE_TRADING_ENABLED=true`). Deploy doc updated to require the split `web` + `worker` roles for any live-enabled deployment |

After the owner's confirmation, Step 4 is **one** fix pass covering only the rows marked "Fix now". Each row ships as its own commit titled `fix: <row id> <short desc> (M3 task 12 step 4)` with a red-first test for each.

**Step 5 — Secret hygiene, final review, PR ready.**
- Secret hygiene: owner runs `git log -p -S'COINBASE_EXCHANGE_API' --all` on a *full* clone (this clone is shallow) or `gitleaks detect`; rotate the old operator key at Coinbase regardless of result. Run a secret scan on the final `main..feat/m3-exchanges` diff
- Final whole-branch review: `main..feat/m3-exchanges` (including the Step 4 fix delta). One fix pass allowed if the review finds anything
- Confirm CI is fully green on PR #7 (Task D0 resolved, 972+ tests passing)
- Mark PR #7 ready. **Do not merge.** Owner merges

- [ ] **Step 1:** Kill-switch migration into the shared member live-submit path; test; commit
- [ ] **Step 2:** Importer cleanup and constant relocation; legacy-order RUNBOOK query; commit
- [ ] **Step 3:** Delete operator key path and adapters; startup deprecation warning; `CONFIGURATION.md` upgrade note names both actions; commit
- [ ] **Step 4:** Owner confirms the triage table above; one fix pass covering the "Fix now" rows with red-first tests; commit per row
- [ ] **Step 5:** Secret hygiene; final whole-branch review on `main..feat/m3-exchanges`; confirm all CI green; mark PR #7 ready; stop. Do not merge

## After M3 (M4 carry-overs)

- **T9-m1** (paper daily-notional / orders-per-day cap for the always-flip pattern). Owner-approved defer to M4 on 2026-12-20. **First M4 carry-over.**
