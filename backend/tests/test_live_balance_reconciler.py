"""M3 task 8: every 15 minutes the worker compares real exchange balances with the live ledger book.

A shortfall (the exchange holds less of a base asset than the live book says) beyond both tolerances halts the member
until an admin releases it, writes a reconciliation requirement and alerts the member and every admin. Holdings above
the book (the member's own coins) are recorded as external_balance and allowed. A balance that cannot be read is never
"no gap": it never halts, and the third failure in a row alerts. No live exchange is called: member balances replay
the recorded ccxt fixture, the operator account a scripted Coinbase stand-in.
"""

import asyncio
import base64
import copy
import inspect
import logging
import types
from datetime import UTC, datetime

import ccxt
import pytest
from test_ccxt_adapter import API_KEY, API_SECRET, FakeCcxtExchange, load
from test_live_fill_recorder import fill, indexed_db
from test_live_unknown_outcome_v2 import FakeExchange, FakeResponse

from scripts.generate_credential_keys import generate
from services.alert_service import AlertService
from services.ccxt_adapter_v2 import CcxtAdapterV2
from services.coinbase_live_execution_adapter_v2 import CoinbaseLiveExecutionAdapterV2
from services.credential_loader_v2 import CredentialLoaderV2, CredentialSuspended, NoActiveCredential
from services.credential_vault_v2 import CredentialOpener, CredentialSealer
from services.live_balance_reconciler_v2 import (
    BALANCE_GAP_ALERT,
    BALANCE_UNAVAILABLE_ALERT,
    FETCH_FAILURES_BEFORE_ALERT,
    GAP_HALT_CREATED_BY,
    GAP_HALT_REASON,
    GAP_TOLERANCE_BASE,
    GAP_TOLERANCE_PCT,
    RECONCILE_INTERVAL_SECONDS,
    LiveBalanceReconcilerV2,
)
from services.live_fill_recorder_v2 import LiveFillRecorderV2
from services.live_limits_v2 import LiveLimitsServiceV2
from services.live_pre_submit_safety_service_v2 import LivePreSubmitSafetyServiceV2

ADMIN = "admin-1"
LEAK = "FAKE-RECONCILER-SECRET-8b41f0"
OPERATOR = "coinbase_exchange_v2"


async def fresh_db():
    db = await indexed_db()
    db.users.docs.append({"id": ADMIN, "roles": ["admin"], "status": "active"})
    return db


async def book(db, user_id: str, exchange: str, base_units: float, *, trade_id: str | None = None, symbol: str = "BTC-USD") -> None:
    """A live buy of base_units booked for the member on that exchange, as a filled live order books it."""
    trade_id = trade_id or f"{user_id}-{exchange}-{symbol}-{base_units}"
    await LiveFillRecorderV2(db).record(user_id, fill(trade_id=trade_id, base_units=base_units, fee=0.01, exchange=exchange, symbol=symbol), live_order_id=f"live-{trade_id}")


def recorded_balance(totals: dict[str, float]) -> dict:
    """The recorded ccxt fetch_balance answer, with its totals replaced."""
    response = copy.deepcopy(load("coinbase_market_data")["responses"]["fetch_balance"])
    response["total"] = dict(totals)
    response["free"] = dict(totals)
    response["used"] = {currency: 0.0 for currency in totals}
    return response


class SpyLoader:
    """Stands in for CredentialLoaderV2: one CcxtAdapterV2 over a replayed balance per adapter_for call."""

    def __init__(self, balances: dict | None = None, *, failures: dict | None = None, errors: dict | None = None):
        self.balances = balances or {}  # (user_id, exchange) -> totals
        self.failures = failures or {}  # (user_id, exchange) -> exception fetch_balance raises
        self.errors = errors or {}  # (user_id, exchange) -> exception adapter_for raises
        self.calls: list[tuple[str, str]] = []
        self.exchanges: list[FakeCcxtExchange] = []

    async def adapter_for(self, user_id: str, exchange: str):
        key = (user_id, exchange)
        self.calls.append(key)
        if key in self.errors:
            raise self.errors[key]
        responses = {"fetch_balance": recorded_balance(self.balances.get(key, {}))}
        failures = {"fetch_balance": self.failures[key]} if key in self.failures else None

        def factory(ccxt_id, config):
            fake = FakeCcxtExchange(ccxt_id, config, responses, failures)
            self.exchanges.append(fake)
            return fake

        return CcxtAdapterV2(exchange, API_KEY, API_SECRET, exchange_factory=factory)


def operator_adapter(accounts=None, *, outcome=None) -> tuple[CoinbaseLiveExecutionAdapterV2, FakeExchange]:
    exchange = FakeExchange(post_outcome=None, get_outcome=outcome if outcome is not None else FakeResponse(200, accounts or []))
    adapter = CoinbaseLiveExecutionAdapterV2(api_key="key", api_secret="c2VjcmV0", passphrase="pass", session_factory=exchange.session_factory, max_retries=0)

    async def never(*args, **kwargs):
        raise AssertionError("the reconciler placed an operator order")

    adapter.place_market_buy = never
    adapter.place_market_sell = never
    return adapter, exchange


def account(currency: str, balance: float) -> dict:
    return {"id": f"acct-{currency}", "currency": currency, "balance": str(balance), "available": str(balance), "hold": "0", "profile_id": "p-1"}


def gap_halts(db, user_id: str) -> list[dict]:
    return [halt for halt in db.live_halts.docs if halt.get("user_id") == user_id and halt.get("active") and halt.get("reason") == GAP_HALT_REASON]


def alerts_of(db, alert_type: str) -> list[dict]:
    return [alert for alert in db.alerts.docs if alert["type"] == alert_type]


def pending_requirements(db, user_id: str) -> list[dict]:
    return [req for req in db.live_post_submit_reconciliation_requirements.docs if req.get("user_id") == user_id and req.get("status") == "pending"]


def assert_no_leak(db, *results, caplog=None):
    for result in results:
        assert LEAK not in repr(result)
        assert API_SECRET not in repr(result)
    for name in ("alerts", "live_halts", "live_post_submit_reconciliation_requirements", "live_balance_reconciliations", "live_balance_fetch_failures"):
        docs = repr(getattr(db, name).docs)
        assert LEAK not in docs, name
        assert API_SECRET not in docs, name
    if caplog is not None:
        assert LEAK not in caplog.text
        assert API_SECRET not in caplog.text


def test_the_tolerances_and_interval_are_the_briefs():
    assert GAP_TOLERANCE_BASE == 1e-8
    assert GAP_TOLERANCE_PCT == 0.005
    assert RECONCILE_INTERVAL_SECONDS == 900
    assert FETCH_FAILURES_BEFORE_ALERT == 3
    assert GAP_HALT_REASON == "live_balance_gap"


@pytest.mark.asyncio
async def test_exchange_below_ledger_beyond_tolerance_halts(caplog):
    caplog.set_level(logging.DEBUG)
    db = await fresh_db()
    await book(db, "member-a", "kraken", 0.01)
    loader = SpyLoader({("member-a", "kraken"): {"BTC": 0.009, "USD": 50.0}})
    reconciler = LiveBalanceReconcilerV2(db, loader, operator_adapter()[0])

    results = await reconciler.run_once(datetime.now(UTC))

    [result] = results
    assert (result["status"], result["exchange"], result["user_ids"]) == ("gap", "kraken", ["member-a"])
    [asset] = [row for row in result["assets"] if row["asset"] == "BTC"]
    assert asset["book_units"] == pytest.approx(0.01)
    assert asset["exchange_units"] == pytest.approx(0.009)
    assert asset["shortfall"] == pytest.approx(0.001)

    [halt] = gap_halts(db, "member-a")
    assert halt["scope"] == "user"
    assert halt["created_by"] == GAP_HALT_CREATED_BY
    assert halt.get("expires_at") is None  # never lapses on its own
    assert (await LivePreSubmitSafetyServiceV2(db).safe_check("member-a"))["allowed"] is False
    # Not even a reduce-only exit gets past it, and the member cannot release it: only an admin can.
    assert await LivePreSubmitSafetyServiceV2(db).halt_record("member-a", reduce_only_exit=True) is not None
    safety = LivePreSubmitSafetyServiceV2(db)
    assert await safety.release_halts(user_id="member-a", scope="user", released_by="member-a", created_by="member-a") == 0
    assert len(gap_halts(db, "member-a")) == 1

    [requirement] = pending_requirements(db, "member-a")
    assert (requirement["kind"], requirement["exchange"], requirement["required"]) == (GAP_HALT_REASON, "kraken", True)
    alerts = alerts_of(db, BALANCE_GAP_ALERT)
    assert sorted(alert["user_id"] for alert in alerts) == sorted(["member-a", ADMIN])
    assert {alert["severity"] for alert in alerts} == {"critical"}
    assert loader.calls == [("member-a", "kraken")]
    assert all(fake.closed for fake in loader.exchanges)  # the member's key lives for one check only
    assert any(report.get("status") == "gap" for report in db.live_balance_reconciliations.docs)

    # A second pass with the gap still there keeps one halt and one requirement; the alert is deduplicated.
    await reconciler.run_once(datetime.now(UTC))
    assert len(gap_halts(db, "member-a")) == 1
    assert len(pending_requirements(db, "member-a")) == 1
    assert {alert["count"] for alert in alerts_of(db, BALANCE_GAP_ALERT)} == {2}
    # The member's lock is released after the check.
    assert db.execution_locks.docs == []
    assert_no_leak(db, results, caplog=caplog)

    # An admin releases it; the next pass with balances restored stays quiet.
    assert await safety.release_halts(user_id="member-a", scope="user", released_by=ADMIN) == 1
    loader.balances[("member-a", "kraken")] = {"BTC": 0.01}
    [after] = await reconciler.run_once(datetime.now(UTC))
    assert after["status"] == "ok"
    assert gap_halts(db, "member-a") == []


@pytest.mark.asyncio
async def test_external_extra_balance_is_not_a_gap():
    db = await fresh_db()
    await book(db, "member-a", "coinbase_advanced", 0.01)
    loader = SpyLoader({("member-a", "coinbase_advanced"): {"BTC": 0.51, "ETH": 2.0, "USD": 900.0}})
    reconciler = LiveBalanceReconcilerV2(db, loader, operator_adapter()[0])

    [result] = await reconciler.run_once(datetime.now(UTC))

    assert result["status"] == "ok"
    [asset] = result["assets"]
    assert asset["asset"] == "BTC"
    assert asset["shortfall"] == 0.0
    assert asset["external_balance"] == pytest.approx(0.5)
    assert gap_halts(db, "member-a") == []
    assert pending_requirements(db, "member-a") == []
    assert alerts_of(db, BALANCE_GAP_ALERT) == []
    [report] = db.live_balance_reconciliations.docs
    assert report["assets"][0]["external_balance"] == pytest.approx(0.5)
    assert (await LivePreSubmitSafetyServiceV2(db).halt_record("member-a")) is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("book_units", "exchange_units"),
    [
        (0.01, 0.01 * (1 - GAP_TOLERANCE_PCT) + 1e-12),  # short by just under 0.5 %
        (1e-9, 0.0),  # short by everything, but below the 1e-8 floor
        (0.01, 0.01),
    ],
    ids=["below_pct", "below_base", "exact"],
)
async def test_within_tolerance_is_quiet(book_units, exchange_units):
    db = await fresh_db()
    await book(db, "member-a", "kraken", book_units)
    loader = SpyLoader({("member-a", "kraken"): {"BTC": exchange_units}})
    reconciler = LiveBalanceReconcilerV2(db, loader, operator_adapter()[0])

    [result] = await reconciler.run_once(datetime.now(UTC))

    assert result["status"] == "ok", result
    assert gap_halts(db, "member-a") == []
    assert pending_requirements(db, "member-a") == []
    assert db.alerts.docs == []


@pytest.mark.asyncio
async def test_a_gap_above_the_floor_and_the_percentage_halts_even_when_small():
    db = await fresh_db()
    await book(db, "member-a", "kraken", 0.01)
    loader = SpyLoader({("member-a", "kraken"): {"BTC": 0.01 * (1 - GAP_TOLERANCE_PCT) - 1e-7}})

    [result] = await LiveBalanceReconcilerV2(db, loader, operator_adapter()[0]).run_once(datetime.now(UTC))

    assert result["status"] == "gap"
    assert len(gap_halts(db, "member-a")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        {"fetch": ccxt.NetworkError(f"connection reset https://api.kraken.example/?key={LEAK}")},
        {"fetch": ccxt.AuthenticationError(f"invalid key {LEAK}")},
        {"open": NoActiveCredential("No active key for this exchange")},
        {"open": CredentialSuspended("The key for this exchange is suspended")},
        {"open": RuntimeError(f"vault broke {LEAK}")},
    ],
    ids=["network_error", "auth_error", "no_active_key", "suspended_key", "unopenable_key"],
)
async def test_balance_fetch_unavailable_does_not_halt_but_alerts_after_three_failures(caplog, failure):
    caplog.set_level(logging.DEBUG)
    db = await fresh_db()
    await book(db, "member-a", "kraken", 0.01)
    key = ("member-a", "kraken")
    loader = SpyLoader(failures={key: failure["fetch"]} if "fetch" in failure else None, errors={key: failure["open"]} if "open" in failure else None)
    reconciler = LiveBalanceReconcilerV2(db, loader, operator_adapter()[0])
    error = type(next(iter(failure.values()))).__name__

    first = await reconciler.run_once(datetime.now(UTC))
    second = await reconciler.run_once(datetime.now(UTC))

    for results in (first, second):
        assert [(result["status"], result["error"]) for result in results] == [("fetch_failed", error)]  # never "ok"
    assert alerts_of(db, BALANCE_UNAVAILABLE_ALERT) == []
    assert gap_halts(db, "member-a") == []

    third = await reconciler.run_once(datetime.now(UTC))

    assert [result["status"] for result in third] == ["fetch_failed"]
    assert gap_halts(db, "member-a") == []
    assert db.live_halts.docs == []
    alerts = alerts_of(db, BALANCE_UNAVAILABLE_ALERT)
    assert sorted(alert["user_id"] for alert in alerts) == sorted(["member-a", ADMIN])
    assert {alert["context"]["error"] for alert in alerts} == {error}
    assert {alert["context"]["consecutive_failures"] for alert in alerts} == {3}

    # A fourth failure within the hour is deduplicated; a success resets the count.
    await reconciler.run_once(datetime.now(UTC))
    assert {alert["count"] for alert in alerts_of(db, BALANCE_UNAVAILABLE_ALERT)} == {2}
    loader.failures.clear()
    loader.errors.clear()
    loader.balances[key] = {"BTC": 0.01}
    [ok] = await reconciler.run_once(datetime.now(UTC))
    assert ok["status"] == "ok"
    [counter] = db.live_balance_fetch_failures.docs
    assert counter["consecutive_failures"] == 0
    assert all(fake.closed for fake in loader.exchanges)
    assert_no_leak(db, first, second, third, caplog=caplog)


@pytest.mark.asyncio
async def test_a_worker_without_the_credential_key_counts_member_checks_as_failures():
    db = await fresh_db()
    await book(db, "member-a", "kraken", 0.01)
    reconciler = LiveBalanceReconcilerV2(db, None, operator_adapter()[0])

    for _ in range(3):
        [result] = await reconciler.run_once(datetime.now(UTC))
        assert (result["status"], result["error"]) == ("fetch_failed", "NoCredentialOpener")

    assert db.live_halts.docs == []
    assert sorted(alert["user_id"] for alert in alerts_of(db, BALANCE_UNAVAILABLE_ALERT)) == sorted(["member-a", ADMIN])


@pytest.mark.asyncio
async def test_the_shared_operator_account_is_compared_with_the_summed_books():
    db = await fresh_db()
    await book(db, "member-a", OPERATOR, 0.01)
    await book(db, "member-b", OPERATOR, 0.02)
    await book(db, "member-c", OPERATOR, 1.0, symbol="ETH-USD")
    loader = SpyLoader()
    # 0.025 BTC covers either member's book on its own, but not their sum (0.03).
    adapter, exchange = operator_adapter([account("BTC", 0.025), account("ETH", 1.0), account("USD", 100.0)])
    reconciler = LiveBalanceReconcilerV2(db, loader, adapter)

    [result] = await reconciler.run_once(datetime.now(UTC))

    assert (result["status"], result["exchange"]) == ("gap", OPERATOR)
    assert result["user_ids"] == ["member-a", "member-b", "member-c"]
    btc = next(row for row in result["assets"] if row["asset"] == "BTC")
    assert btc["book_units"] == pytest.approx(0.03)
    assert btc["shortfall"] == pytest.approx(0.005)
    # The shortfall cannot be put on one member: every member holding BTC there is halted. ETH is whole.
    assert len(gap_halts(db, "member-a")) == 1
    assert len(gap_halts(db, "member-b")) == 1
    assert gap_halts(db, "member-c") == []
    assert sorted(alert["user_id"] for alert in alerts_of(db, BALANCE_GAP_ALERT)) == sorted(["member-a", "member-b", ADMIN])
    assert len(pending_requirements(db, "member-a")) == 1
    assert len(pending_requirements(db, "member-b")) == 1
    assert loader.calls == []  # the operator account is never read with a member's key
    assert exchange.posts == []
    assert exchange.gets == [f"{adapter.base_url}/accounts"]  # one read of the shared account per pass
    assert db.execution_locks.docs == []

    # Gate fix I-1: the member-facing copies carry no other-member ids, no summed book, and no operator balance.
    # Ruling shape: member context = {user_id, exchange, asset, book_units, shared_account_shortfall}.
    member_a_alerts = [alert for alert in alerts_of(db, BALANCE_GAP_ALERT) if alert["user_id"] == "member-a"]
    assert len(member_a_alerts) == 1
    a_context = member_a_alerts[0]["context"]
    a_message = member_a_alerts[0]["message"]
    assert "member-b" not in repr(a_context) and "member-b" not in a_message
    assert "member-c" not in repr(a_context) and "member-c" not in a_message
    assert "0.025" not in repr(a_context) and "0.025" not in a_message  # the operator account's BTC balance
    # The summed book (0.03) and member-b's own (0.02) must not appear as values in the member copy.
    for value in a_context.values():
        for forbidden in (0.025, 0.03, 0.02):
            if isinstance(value, (int, float)):
                assert value != pytest.approx(forbidden), (forbidden, a_context)
    assert a_context.get("user_id") == "member-a"
    assert "user_ids" not in a_context
    assert a_context.get("shared_account_shortfall") is True
    assert a_context.get("asset") == "BTC"
    assert a_context.get("book_units") == pytest.approx(0.01)  # member-a's own book, not the sum
    assert "exchange_units" not in a_context
    assert "shortfall" not in a_context  # the shortfall comes from the summed figures; keep it out of the member copy
    # The member-visible message mentions only this member, not the count of other halted members.
    assert "2 member" not in a_message
    assert "member(s)" not in a_message
    # Member requirement records contain only this member's figures: no summed book, no operator total, no other ids.
    [requirement] = pending_requirements(db, "member-a")
    req_assets = requirement.get("assets") or []
    assert "member-b" not in repr(req_assets)
    assert "member-c" not in repr(req_assets)
    for row in req_assets:
        for value in row.values():
            if isinstance(value, (int, float)):
                for forbidden in (0.025, 0.03, 0.02):
                    assert value != pytest.approx(forbidden), (forbidden, row)
    assert [row["asset"] for row in req_assets] == ["BTC"]
    assert req_assets[0]["book_units"] == pytest.approx(0.01)
    assert "exchange_units" not in req_assets[0]
    # The admin alert still carries the full group context: both halted member ids, the summed book, and the operator balance.
    [admin_alert] = [alert for alert in alerts_of(db, BALANCE_GAP_ALERT) if alert["user_id"] == ADMIN]
    admin_ctx = admin_alert["context"]
    assert sorted(admin_ctx.get("user_ids") or []) == ["member-a", "member-b"]
    admin_btc = next(row for row in admin_ctx["assets"] if row["asset"] == "BTC")
    assert admin_btc["book_units"] == pytest.approx(0.03)
    assert admin_btc["exchange_units"] == pytest.approx(0.025)


@pytest.mark.asyncio
async def test_the_shared_operator_account_covering_the_summed_books_is_quiet():
    db = await fresh_db()
    await book(db, "member-a", OPERATOR, 0.01)
    await book(db, "member-b", OPERATOR, 0.02)
    adapter, _ = operator_adapter([account("BTC", 0.04)])

    [result] = await LiveBalanceReconcilerV2(db, SpyLoader(), adapter).run_once(datetime.now(UTC))

    assert result["status"] == "ok"
    assert result["assets"][0]["external_balance"] == pytest.approx(0.01)
    assert db.live_halts.docs == []
    assert db.alerts.docs == []


@pytest.mark.asyncio
async def test_an_unreadable_operator_account_counts_for_each_member_on_it():
    db = await fresh_db()
    await book(db, "member-a", OPERATOR, 0.01)
    await book(db, "member-b", OPERATOR, 0.02)
    adapter, _ = operator_adapter(outcome=TimeoutError(f"read timed out {LEAK}"))
    reconciler = LiveBalanceReconcilerV2(db, SpyLoader(), adapter)

    for _ in range(3):
        [result] = await reconciler.run_once(datetime.now(UTC))
        assert result["status"] == "fetch_failed"

    assert db.live_halts.docs == []
    assert sorted(alert["user_id"] for alert in alerts_of(db, BALANCE_UNAVAILABLE_ALERT)) == sorted(["member-a", "member-b", ADMIN])

    # Gate fix I-1: member-facing live_balance_unavailable alerts carry only the member's own id, not the group list.
    [member_a_alert] = [alert for alert in alerts_of(db, BALANCE_UNAVAILABLE_ALERT) if alert["user_id"] == "member-a"]
    a_text = repr(member_a_alert)
    assert "member-b" not in a_text
    a_ctx = member_a_alert["context"]
    assert a_ctx.get("user_id") == "member-a"
    assert "user_ids" not in a_ctx
    # The admin alert carries both halted member ids.
    [admin_alert] = [alert for alert in alerts_of(db, BALANCE_UNAVAILABLE_ALERT) if alert["user_id"] == ADMIN]
    assert sorted(admin_alert["context"].get("user_ids") or []) == ["member-a", "member-b"]
    assert_no_leak(db)


@pytest.mark.asyncio
async def test_get_alerts_for_a_member_leaks_no_other_member_or_operator_figures():
    """Gate fix I-1: GET /api/alerts is a thin wrapper over AlertService.list_alerts(user_id); the alerts a halted member
    reads for themself must never contain another member's id, the summed book units, or the operator account's total."""
    db = await fresh_db()
    await book(db, "member-a", OPERATOR, 0.01)
    await book(db, "member-b", OPERATOR, 0.02)
    adapter, _ = operator_adapter([account("BTC", 0.025), account("USD", 100.0)])
    reconciler = LiveBalanceReconcilerV2(db, SpyLoader(), adapter)

    await reconciler.run_once(datetime.now(UTC))

    alerts_service = AlertService(db)
    a_alerts = await alerts_service.list_alerts("member-a", limit=100)
    assert a_alerts, "the halted member should have at least one alert on /api/alerts"
    for alert in a_alerts:
        ctx = alert.get("context") or {}
        message = alert.get("message") or ""
        assert "member-b" not in repr(ctx) and "member-b" not in message
        assert "user_ids" not in ctx
        assert "exchange_units" not in ctx
        for value in ctx.values():
            if isinstance(value, (int, float)):
                for forbidden in (0.025, 0.03, 0.02):
                    assert value != pytest.approx(forbidden), (alert["type"], forbidden, ctx)
        for row in ctx.get("assets") or []:
            assert "exchange_units" not in row
            for value in row.values():
                if isinstance(value, (int, float)):
                    for forbidden in (0.025, 0.03, 0.02):
                        assert value != pytest.approx(forbidden), (alert["type"], forbidden, row)
    # Admin side still sees the full context (both halted member ids reach the admin alerts).
    admin_alerts = await alerts_service.list_alerts(ADMIN, limit=100)
    admin_ctxs = [alert.get("context") or {} for alert in admin_alerts]
    assert any("member-b" in (ctx.get("user_ids") or []) for ctx in admin_ctxs)


@pytest.mark.asyncio
async def test_each_member_is_checked_with_their_own_key_on_each_exchange():
    pub, priv = generate()
    sealer, opener = CredentialSealer(base64.b64decode(pub)), CredentialOpener(base64.b64decode(priv))
    db = await fresh_db()
    for record_id, user_id, exchange in (("a", "member-a", "kraken"), ("b", "member-b", "coinbase_advanced"), ("x", "member-a", "coinbase_advanced")):
        await db.exchange_credentials.insert_one(
            {
                "id": record_id,
                "user_id": user_id,
                "exchange": exchange,
                "status": "active",
                "sealed": sealer.seal({"api_key": f"key-of-{user_id}-{exchange}", "api_secret": f"secret-of-{user_id}-{exchange}"}),
                "created_at": "2026-12-01T00:00:00+00:00",
            }
        )
    await book(db, "member-a", "kraken", 0.01)
    await book(db, "member-b", "coinbase_advanced", 0.02)
    made: list[tuple[str, str, str]] = []
    totals = {("kraken", "key-of-member-a-kraken"): {"BTC": 0.01}, ("coinbase_advanced", "key-of-member-b-coinbase_advanced"): {"BTC": 0.001}}

    def adapter_factory(exchange_id, api_key, api_secret):
        made.append((exchange_id, api_key, api_secret))
        responses = {"fetch_balance": recorded_balance(totals[(exchange_id, api_key)])}
        return CcxtAdapterV2(exchange_id, api_key, api_secret, exchange_factory=lambda ccxt_id, config: FakeCcxtExchange(ccxt_id, config, responses))

    reconciler = LiveBalanceReconcilerV2(db, CredentialLoaderV2(db, opener, adapter_factory), operator_adapter()[0])

    results = await reconciler.run_once(datetime.now(UTC))

    assert {(result["exchange"], tuple(result["user_ids"])): result["status"] for result in results} == {
        ("kraken", ("member-a",)): "ok",
        ("coinbase_advanced", ("member-b",)): "gap",
    }
    # member-a has a coinbase_advanced key but no live book there: it is not opened.
    assert sorted(made) == sorted([("kraken", "key-of-member-a-kraken", "secret-of-member-a-kraken"), ("coinbase_advanced", "key-of-member-b-coinbase_advanced", "secret-of-member-b-coinbase_advanced")])
    assert gap_halts(db, "member-a") == []
    assert len(gap_halts(db, "member-b")) == 1
    for name in ("alerts", "live_halts", "live_post_submit_reconciliation_requirements", "live_balance_reconciliations"):
        assert "secret-of-" not in repr(getattr(db, name).docs)


@pytest.mark.asyncio
async def test_members_without_an_open_live_position_are_not_checked():
    db = await fresh_db()
    recorder = LiveFillRecorderV2(db)
    await recorder.record("member-a", fill(trade_id="b-1", base_units=0.01, fee=0.01, exchange="kraken"), live_order_id="live-1")
    await recorder.record("member-a", fill(trade_id="s-1", side="SELL", base_units=0.01, fee=0.01, exchange="kraken"), live_order_id="live-2")
    loader = SpyLoader()

    assert await LiveBalanceReconcilerV2(db, loader, operator_adapter()[0]).run_once(datetime.now(UTC)) == []
    assert loader.calls == []


@pytest.mark.asyncio
async def test_one_members_failure_never_stops_the_others(caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    db = await fresh_db()
    await book(db, "member-a", "kraken", 0.01)
    await book(db, "member-b", "kraken", 0.01)
    await book(db, "member-c", "kraken", 0.01)
    loader = SpyLoader({("member-b", "kraken"): {"BTC": 0.001}, ("member-c", "kraken"): {"BTC": 0.01}}, errors={("member-a", "kraken"): ZeroDivisionError(f"crash {LEAK}")})
    reconciler = LiveBalanceReconcilerV2(db, loader, operator_adapter()[0])
    real_compare = reconciler._compare_and_act

    async def crashing_for_c(group, *args, **kwargs):
        if group.user_ids == ["member-c"]:
            raise KeyError(f"bad {LEAK}")
        return await real_compare(group, *args, **kwargs)

    monkeypatch.setattr(reconciler, "_compare_and_act", crashing_for_c)

    results = await reconciler.run_once(datetime.now(UTC))

    by_user = {result["user_ids"][0]: result for result in results}
    assert (by_user["member-a"]["status"], by_user["member-a"]["error"]) == ("fetch_failed", "ZeroDivisionError")
    assert by_user["member-b"]["status"] == "gap"
    assert (by_user["member-c"]["status"], by_user["member-c"]["error"]) == ("error", "KeyError")
    assert len(gap_halts(db, "member-b")) == 1
    assert db.execution_locks.docs == []  # member-c's lock is released even though its check crashed
    assert_no_leak(db, results, caplog=caplog)


@pytest.mark.asyncio
async def test_a_busy_live_limits_lock_defers_the_check_and_never_counts_as_no_gap():
    db = await fresh_db()
    await book(db, "member-a", "kraken", 0.01)
    holder = await LiveLimitsServiceV2(db, bid_for=None).acquire_lock("member-a")  # an order is being placed and booked
    assert holder["acquired"]
    loader = SpyLoader({("member-a", "kraken"): {"BTC": 0.0}})
    reconciler = LiveBalanceReconcilerV2(db, loader, operator_adapter()[0], lock_wait_seconds=0.05)

    [result] = await reconciler.run_once(datetime.now(UTC))

    assert (result["status"], result["error"]) == ("fetch_failed", "LiveLimitsLockBusy")
    assert loader.calls == []  # the balance is read only while no booking can run
    assert db.live_halts.docs == []
    [counter] = db.live_balance_fetch_failures.docs
    assert counter["consecutive_failures"] == 1


@pytest.mark.asyncio
async def test_a_slow_balance_fetch_is_bounded_and_counts_as_a_failure():
    db = await fresh_db()
    await book(db, "member-a", "kraken", 0.01)

    class SlowLoader(SpyLoader):
        async def adapter_for(self, user_id, exchange):
            adapter = await super().adapter_for(user_id, exchange)

            async def slow():
                await asyncio.sleep(5)
                return {"BTC": 0.01}

            adapter.fetch_balances = slow
            return adapter

    loader = SlowLoader()
    reconciler = LiveBalanceReconcilerV2(db, loader, operator_adapter()[0], fetch_timeout_seconds=0.05)

    [result] = await asyncio.wait_for(reconciler.run_once(datetime.now(UTC)), timeout=3)

    assert (result["status"], result["error"]) == ("fetch_failed", "TimeoutError")
    assert db.execution_locks.docs == []
    assert all(fake.closed for fake in loader.exchanges)


def test_the_reconciler_never_places_or_cancels_an_order():
    import services.live_balance_reconciler_v2 as module

    source = inspect.getsource(module)
    for call in ("create_market_order", "place_market_", "cancel_order", ".ledger_entries"):
        assert call not in source


@pytest.mark.asyncio
async def test_the_operator_adapter_reads_balances_from_its_accounts():
    adapter, exchange = operator_adapter([account("BTC", 0.25), account("USD", 10.5), {"currency": "ETH", "balance": "0", "available": "0", "hold": "0"}])

    assert await adapter.fetch_balances() == {"BTC": 0.25, "USD": 10.5}
    assert exchange.posts == []


@pytest.mark.asyncio
async def test_the_worker_reconciles_every_fifteen_minutes_and_a_failed_pass_never_stops_it(caplog):
    import worker

    caplog.set_level(logging.DEBUG)
    calls: list[datetime] = []

    class FlakyReconciler:
        async def run_once(self, now):
            calls.append(now)
            if len(calls) == 1:
                raise RuntimeError(f"boom {LEAK}")
            return [{"status": "gap"}, {"status": "ok"}]

    await asyncio.wait_for(worker.run_live_balance_reconciler(FlakyReconciler(), lambda: len(calls) >= 2, interval=0), timeout=5)

    assert len(calls) == 2
    assert inspect.signature(worker.run_live_balance_reconciler).parameters["interval"].default == RECONCILE_INTERVAL_SECONDS
    assert LEAK not in caplog.text


@pytest.mark.asyncio
async def test_the_worker_starts_the_reconciler_loop(monkeypatch):
    import worker

    started: list[str] = []

    class FakeManager:
        def __init__(self, database, health=None):
            self.running = True

        async def start_manager(self):
            await asyncio.Event().wait()

        async def stop_manager(self):
            pass

    class FakeSweep:
        def __init__(self, database):
            pass

        async def run_forever(self, stop_requested):
            await asyncio.Event().wait()

    class FakeResolver:
        async def resolve_all(self, now):
            return []

    async def fake_loop(reconciler, stop_requested, interval=RECONCILE_INTERVAL_SECONDS):
        started.append(reconciler)
        await asyncio.Event().wait()

    monkeypatch.setattr(worker, "BotManager", FakeManager)
    monkeypatch.setattr(worker, "CredentialSweepV2", FakeSweep)
    monkeypatch.setattr(worker, "build_credential_health", lambda database: None)
    monkeypatch.setattr(worker, "build_unknown_order_resolver", lambda database: FakeResolver())
    monkeypatch.setattr(worker, "build_live_balance_reconciler", lambda database: "the-reconciler")
    monkeypatch.setattr(worker, "run_live_balance_reconciler", fake_loop)
    monkeypatch.setattr(worker, "client", types.SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(worker, "signal", types.SimpleNamespace())

    task = asyncio.create_task(worker.run_worker())
    for _ in range(200):
        await asyncio.sleep(0.01)
        if started:
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert started == ["the-reconciler"]
