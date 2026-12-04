"""M3 task 7: the worker resolves submit_unknown live orders by client order id, at startup and every 5 minutes.

Each order is looked up through the adapter of the exchange that placed it (the operator adapter, or one opened from
the order owner's own key), its fills are booked once and only when complete, and nothing is ever re-submitted.
No live exchange is called: ccxt orders replay the recorded fixtures, operator orders a scripted Coinbase stand-in.
"""

import asyncio
import base64
import copy
import inspect
import logging
import types
from datetime import UTC, datetime, timedelta

import ccxt
import pytest
from test_ccxt_adapter import API_KEY, API_SECRET, FakeCcxtExchange, load
from test_live_fill_recorder import indexed_db, live_entries
from test_live_unknown_outcome_v2 import FakeExchange, FakeResponse, build_service, place_buy

import services.unknown_order_resolver_v2 as resolver_module
from scripts.generate_credential_keys import generate
from services.ccxt_adapter_v2 import CcxtAdapterV2
from services.coinbase_live_execution_adapter_v2 import CoinbaseLiveExecutionAdapterV2, CoinbaseLiveExecutionError
from services.credential_loader_v2 import CredentialLoaderV2, CredentialSuspended, NoActiveCredential
from services.credential_vault_v2 import CredentialOpener, CredentialSealer, CredentialVaultError
from services.live_manual_order_lifecycle_service_v2 import LiveManualOrderLifecycleServiceV2
from services.live_order_state_service_v2 import LiveOrderStateServiceV2
from services.live_pre_submit_safety_service_v2 import LivePreSubmitSafetyServiceV2
from services.live_trading_service_v2 import LiveTradingServiceV2
from services.unknown_order_resolver_v2 import RESOLVE_INTERVAL_SECONDS, UNRESOLVABLE_ALERT, UnknownOrderResolverV2

ADMIN = "admin-1"
LEAK = "FAKE-RESOLVER-SECRET-4c7d21"
KRAKEN_CLIENT_ID = "m3-kraken-buy-1"
COINBASE_CLIENT_ID = "m3-coinbase-buy-1"
FILLED_LEGACY = {"id": "ex-legacy-1", "status": "done", "filled_size": "0.0002", "executed_value": "10.0", "fill_fees": "0.01", "product_id": "BTC-USD", "side": "buy"}


def later(minutes: float = 16) -> datetime:
    return datetime.now(UTC) + timedelta(minutes=minutes)


async def fresh_db():
    db = await indexed_db()
    db.users.docs.append({"id": ADMIN, "roles": ["admin"], "status": "active"})
    return db


async def seed_unknown(db, *, user_id: str, client_order_id: str, exchange: str | None = "kraken", side: str = "BUY", notional: float = 25.0) -> str:
    """A live order left submit_unknown with its member halted, as LiveTradingServiceV2 leaves one after a lost answer.

    exchange None makes an order from before the exchange was recorded on orders.
    """
    lifecycle = LiveManualOrderLifecycleServiceV2(db)
    if exchange is None:
        order = await lifecycle.states.create_order(
            user_id=user_id, symbol="BTC-USD", side=side, notional_usd=notional, client_order_id=client_order_id, metadata={"dry_run": False}
        )
    else:
        order = await lifecycle.begin(
            user_id=user_id, symbol="BTC-USD", side=side, notional_usd=notional, base_units=None, client_order_id=client_order_id, exchange=exchange
        )
    order_id = order["order_id"]
    for state in ("gate_checked", "risk_checked", "approved", "submit_unknown"):
        await lifecycle.states.transition(order_id=order_id, next_state=state, reason="test")
    await lifecycle.pre_submit.create_halt(user_id=user_id, scope="user", reason=LiveTradingServiceV2.unknown_outcome_halt_reason(order_id), created_by="test")
    return order_id


def operator_service(db, exchange: FakeExchange | None = None) -> tuple[LiveTradingServiceV2, FakeExchange]:
    exchange = exchange or FakeExchange(post_outcome=None, get_outcome=None)
    adapter = CoinbaseLiveExecutionAdapterV2(api_key="key", api_secret="c2VjcmV0", passphrase="pass", session_factory=exchange.session_factory, max_retries=0)

    async def never(*args, **kwargs):
        raise AssertionError("the resolver placed an operator order")

    adapter.place_market_buy = never
    adapter.place_market_sell = never
    return LiveTradingServiceV2(db, adapter=adapter), exchange


class SpyLoader:
    """Stands in for CredentialLoaderV2: one CcxtAdapterV2 over a replayed fixture per adapter_for call, whose
    create_market_order fails the test. Records every call, every fake exchange and every adapter."""

    def __init__(self, fixtures: dict, *, patches: dict | None = None, failures: dict | None = None, errors: dict | None = None):
        self.fixtures = fixtures  # (user_id, exchange) -> fixture name
        self.patches = patches or {}  # (user_id, exchange) -> function changing the replayed responses
        self.failures = failures or {}  # (user_id, exchange) -> {ccxt method: exception}
        self.errors = errors or {}  # (user_id, exchange) -> exception adapter_for raises
        self.calls: list[tuple[str, str]] = []
        self.exchanges: list[FakeCcxtExchange] = []
        self.created: list[tuple] = []

    async def adapter_for(self, user_id: str, exchange: str):
        key = (user_id, exchange)
        self.calls.append(key)
        if key in self.errors:
            raise self.errors[key]
        fixture = load(self.fixtures[key])
        responses = copy.deepcopy(fixture["responses"])
        if key in self.patches:
            self.patches[key](responses)

        def factory(ccxt_id, config):
            fake = FakeCcxtExchange(ccxt_id, config, responses, self.failures.get(key))
            self.exchanges.append(fake)
            return fake

        adapter = CcxtAdapterV2(exchange, API_KEY, API_SECRET, exchange_factory=factory)

        async def no_create(*args, **kwargs):
            self.created.append(args)
            raise AssertionError("the resolver called create_market_order")

        adapter.create_market_order = no_create
        return adapter


def states_after_unknown(db, order_id: str) -> list[str]:
    states = [doc["state"] for doc in sorted(db.live_order_transitions.docs, key=lambda doc: doc["sequence"]) if doc["order_id"] == order_id]
    return states[states.index("submit_unknown") + 1 :]


async def state_of(db, order_id: str) -> str:
    return (await LiveOrderStateServiceV2(db).latest_transition(order_id))["state"]


def active_halts(db, user_id: str) -> list[dict]:
    return [halt for halt in db.live_halts.docs if halt.get("user_id") == user_id and halt.get("active")]


def alerts_of(db, alert_type: str) -> list[dict]:
    return [alert for alert in db.alerts.docs if alert["type"] == alert_type]


def assert_no_leak(db, *results, caplog=None):
    for result in results:
        assert LEAK not in repr(result)
    for collection in ("live_order_transitions", "live_order_audits", "alerts", "live_halts", "ledger_entries"):
        assert LEAK not in repr(getattr(db, collection).docs), collection
    if caplog is not None:
        assert LEAK not in caplog.text


@pytest.mark.asyncio
async def test_restart_resolves_a_filled_unknown_order_and_records_its_fills_once():
    db = await fresh_db()
    order_id = await seed_unknown(db, user_id="member-a", client_order_id=KRAKEN_CLIENT_ID)
    loader = SpyLoader({("member-a", "kraken"): "kraken_market_buy"})
    service, _ = operator_service(db)
    resolver = UnknownOrderResolverV2(db, service, loader)
    expected = load("kraken_market_buy")["expected"]

    results = await resolver.resolve_all(datetime.now(UTC))

    assert [(result["live_order_id"], result["status"]) for result in results] == [(order_id, "filled")], results
    assert states_after_unknown(db, order_id) == ["acknowledged", "filled", "reconciliation_pending"]
    entries = live_entries(db)
    assert sorted(entry["event_type"] for entry in entries) == ["BUY_FILL", "BUY_FILL", "FEE", "FEE"]
    assert {entry["trade_id"] for entry in entries} == set(expected["trade_ids"])
    assert {(entry["exchange"], entry["client_order_id"], entry["user_id"]) for entry in entries} == {("kraken", KRAKEN_CLIENT_ID, "member-a")}
    assert active_halts(db, "member-a") == []
    assert loader.calls == [("member-a", "kraken")]
    assert loader.exchanges[0].closed is True  # the member's key lives for this one order only
    assert loader.created == []
    assert (await LiveOrderStateServiceV2(db).verify_chain(order_id))["status"] == "ok"

    # A later pass finds nothing unknown and books nothing more; booking the same fills again writes nothing.
    assert await resolver.resolve_all(later()) == []
    fills = results[0]["order"]["fills"]
    assert [fill["trade_id"] for fill in fills] == expected["trade_ids"]
    again = await service._record_fills(user_id="member-a", live_order_id=order_id, fills=[resolver_fill(fill) for fill in fills])
    assert again["status"] == "already_recorded"
    assert len(live_entries(db)) == 4


def resolver_fill(values: dict):
    from services.live_fill_recorder_v2 import ExchangeFill

    return ExchangeFill(**values)


@pytest.mark.asyncio
async def test_resolution_never_calls_create_market_order():
    db = await fresh_db()
    await seed_unknown(db, user_id="member-a", client_order_id=KRAKEN_CLIENT_ID)
    await seed_unknown(db, user_id="member-b", client_order_id=COINBASE_CLIENT_ID, exchange="coinbase_advanced")
    await seed_unknown(db, user_id="member-c", client_order_id="m3-kraken-never-placed")
    await seed_unknown(db, user_id="member-d", client_order_id="m3-coinbase-not-listed", exchange="coinbase_advanced")
    await seed_unknown(db, user_id="member-e", client_order_id="legacy-unknown", exchange=None)

    def nothing_listed(responses):
        responses["fetch_open_orders"] = []
        responses["fetch_closed_orders"] = []

    loader = SpyLoader(
        {
            ("member-a", "kraken"): "kraken_market_buy",
            ("member-b", "coinbase_advanced"): "coinbase_market_buy",
            ("member-c", "kraken"): "kraken_market_buy",
            ("member-d", "coinbase_advanced"): "coinbase_market_buy",
        },
        patches={("member-c", "kraken"): nothing_listed},
    )
    service, operator_exchange = operator_service(db, FakeExchange(post_outcome=None, get_outcome=TimeoutError("lookup timed out")))
    resolver = UnknownOrderResolverV2(db, service, loader)

    first = await resolver.resolve_all(datetime.now(UTC))
    second = await resolver.resolve_all(later())

    assert {result["status"] for result in first} >= {"filled", "submit_unknown"}
    assert any(result["status"] == "failed" for result in second)
    assert loader.created == []
    assert all(fake.called("create_order") == [] for fake in loader.exchanges)
    assert operator_exchange.posts == []
    assert len(operator_exchange.gets) == 2  # looked up on each pass, never sent
    for source in (inspect.getsource(resolver_module), inspect.getsource(LiveTradingServiceV2.resolve_unknown), inspect.getsource(LiveTradingServiceV2._resolve_unknown_locked)):
        assert "create_market_order" not in source
        assert "place_market_" not in source


@pytest.mark.asyncio
async def test_not_found_after_fifteen_minutes_marks_failed_and_alerts():
    db = await fresh_db()
    order_id = await seed_unknown(db, user_id="member-c", client_order_id="m3-kraken-never-placed")

    def nothing_listed(responses):
        responses["fetch_open_orders"] = []
        responses["fetch_closed_orders"] = []

    loader = SpyLoader({("member-c", "kraken"): "kraken_market_buy"}, patches={("member-c", "kraken"): nothing_listed})
    resolver = UnknownOrderResolverV2(db, operator_service(db)[0], loader)

    early = await resolver.resolve_all(later(5))

    assert [(result["status"], result["resolution"]) for result in early] == [("submit_unknown", "not_found_yet")]
    assert await state_of(db, order_id) == "submit_unknown"
    assert len(active_halts(db, "member-c")) == 1
    assert alerts_of(db, "live_order_unknown_not_found") == []

    late = await resolver.resolve_all(later(16))

    assert [result["status"] for result in late] == ["failed"]
    assert await state_of(db, order_id) == "failed"
    assert active_halts(db, "member-c") == []
    alerts = alerts_of(db, "live_order_unknown_not_found")
    assert sorted(alert["user_id"] for alert in alerts) == sorted(["member-c", ADMIN])
    assert {alert["severity"] for alert in alerts} == {"critical"}
    assert {alert["context"]["live_order_id"] for alert in alerts} == {order_id}
    assert live_entries(db) == []
    assert loader.created == []
    assert await resolver.resolve_all(later(30)) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("member", "exchange", "client_order_id", "fixture", "failures"),
    [
        ("member-a", "kraken", KRAKEN_CLIENT_ID, "kraken_market_buy", {"fetch_open_orders": ccxt.NetworkError(f"connection reset at https://api.kraken.example/?key={LEAK}")}),
        ("member-a", "kraken", KRAKEN_CLIENT_ID, "kraken_market_buy", {"fetch_closed_orders": ccxt.ExchangeNotAvailable(f"maintenance {LEAK}")}),
        # Coinbase Advanced cannot prove a miss: an order not in the listed page is inconclusive, not "never placed".
        ("member-b", "coinbase_advanced", "m3-coinbase-not-listed", "coinbase_market_buy", None),
    ],
    ids=["kraken_network_error", "kraken_maintenance", "coinbase_inconclusive"],
)
async def test_lookup_unavailable_leaves_the_order_unknown_and_blocks_new_orders(caplog, member, exchange, client_order_id, fixture, failures):
    caplog.set_level(logging.DEBUG)
    db = await fresh_db()
    order_id = await seed_unknown(db, user_id=member, client_order_id=client_order_id, exchange=exchange)
    loader = SpyLoader({(member, exchange): fixture}, failures={(member, exchange): failures} if failures else None)
    resolver = UnknownOrderResolverV2(db, operator_service(db)[0], loader)

    results = await resolver.resolve_all(later(16))

    assert [(result["status"], result["resolution"]) for result in results] == [("submit_unknown", "lookup_failed")], results
    assert await state_of(db, order_id) == "submit_unknown"
    assert [halt["reason"] for halt in active_halts(db, member)] == [LiveTradingServiceV2.unknown_outcome_halt_reason(order_id)]
    assert (await LivePreSubmitSafetyServiceV2(db).safe_check(member))["allowed"] is False
    assert live_entries(db) == []
    assert loader.created == []
    assert any(audit.get("status") == "resolve_lookup_failed" for audit in db.live_order_audits.docs)
    assert_no_leak(db, results, caplog=caplog)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [NoActiveCredential("No active key for this exchange"), CredentialSuspended("The key is suspended"), CredentialVaultError(f"cannot open {LEAK}")],
    ids=["no_active_key", "suspended_key", "vault_error"],
)
async def test_an_owner_key_that_cannot_be_opened_keeps_the_order_unknown_and_alerts(caplog, error):
    caplog.set_level(logging.DEBUG)
    db = await fresh_db()
    order_id = await seed_unknown(db, user_id="member-a", client_order_id=KRAKEN_CLIENT_ID)
    loader = SpyLoader({}, errors={("member-a", "kraken"): error})
    resolver = UnknownOrderResolverV2(db, operator_service(db)[0], loader)

    first = await resolver.resolve_all(later(16))
    second = await resolver.resolve_all(later(20))

    for results in (first, second):
        assert [(result["status"], result["resolution"], result["error"]) for result in results] == [
            ("submit_unknown", "credential_unavailable", type(error).__name__)
        ]
    # Never "not found": the order is not failed however long it waits, and its member stays blocked.
    assert await state_of(db, order_id) == "submit_unknown"
    assert len(active_halts(db, "member-a")) == 1
    alerts = alerts_of(db, UNRESOLVABLE_ALERT)
    assert sorted(alert["user_id"] for alert in alerts) == sorted(["member-a", ADMIN])
    assert {alert["count"] for alert in alerts} == {2}  # deduplicated within the hour
    assert {alert["context"]["error"] for alert in alerts} == {type(error).__name__}
    assert_no_leak(db, first, second, caplog=caplog)


@pytest.mark.asyncio
async def test_a_worker_without_the_credential_key_leaves_member_orders_unknown_and_alerts():
    db = await fresh_db()
    order_id = await seed_unknown(db, user_id="member-a", client_order_id=KRAKEN_CLIENT_ID)
    resolver = UnknownOrderResolverV2(db, operator_service(db)[0], None)

    results = await resolver.resolve_all(later(16))

    assert [(result["status"], result["resolution"]) for result in results] == [("submit_unknown", "credential_unavailable")]
    assert await state_of(db, order_id) == "submit_unknown"
    assert sorted(alert["user_id"] for alert in alerts_of(db, UNRESOLVABLE_ALERT)) == sorted(["member-a", ADMIN])


@pytest.mark.asyncio
async def test_each_order_is_resolved_with_its_own_owners_key():
    pub, priv = generate()
    sealer, opener = CredentialSealer(base64.b64decode(pub)), CredentialOpener(base64.b64decode(priv))
    db = await fresh_db()
    for record_id, user_id, exchange in (("a", "member-a", "kraken"), ("b", "member-b", "coinbase_advanced"), ("c", "member-c", "kraken")):
        await db.exchange_credentials.insert_one(
            {
                "id": record_id,
                "user_id": user_id,
                "exchange": exchange,
                "status": "active",
                "sealed": sealer.seal({"api_key": f"key-of-{user_id}", "api_secret": f"secret-of-{user_id}"}),
                "created_at": "2026-12-01T00:00:00+00:00",
            }
        )
    order_a = await seed_unknown(db, user_id="member-a", client_order_id=KRAKEN_CLIENT_ID)
    order_b = await seed_unknown(db, user_id="member-b", client_order_id=COINBASE_CLIENT_ID, exchange="coinbase_advanced")
    made: list[tuple[str, str, str]] = []
    fixtures = {"kraken": "kraken_market_buy", "coinbase_advanced": "coinbase_market_buy"}

    def adapter_factory(exchange_id, api_key, api_secret):
        made.append((exchange_id, api_key, api_secret))
        responses = copy.deepcopy(load(fixtures[exchange_id])["responses"])
        return CcxtAdapterV2(exchange_id, api_key, api_secret, exchange_factory=lambda ccxt_id, config: FakeCcxtExchange(ccxt_id, config, responses))

    resolver = UnknownOrderResolverV2(db, operator_service(db)[0], CredentialLoaderV2(db, opener, adapter_factory))

    results = await resolver.resolve_all(datetime.now(UTC))

    assert {result["live_order_id"]: result["status"] for result in results} == {order_a: "filled", order_b: "filled"}
    assert made == [("kraken", "key-of-member-a", "secret-of-member-a"), ("coinbase_advanced", "key-of-member-b", "secret-of-member-b")]
    by_user = {(entry["user_id"], entry["exchange"]) for entry in live_entries(db)}
    assert by_user == {("member-a", "kraken"), ("member-b", "coinbase_advanced")}


@pytest.mark.asyncio
async def test_an_unrecognized_exchange_stays_unknown_and_alerts():
    db = await fresh_db()
    order_id = await seed_unknown(db, user_id="member-a", client_order_id="m3-binance-1", exchange="binance")
    loader = SpyLoader({})
    resolver = UnknownOrderResolverV2(db, operator_service(db)[0], loader)

    first = await resolver.resolve_all(later(16))
    second = await resolver.resolve_all(later(20))

    for results in (first, second):
        assert [(result["status"], result["resolution"]) for result in results] == [("submit_unknown", "unrecognized_exchange")]
    assert await state_of(db, order_id) == "submit_unknown"
    assert len(active_halts(db, "member-a")) == 1
    assert loader.calls == []
    alerts = alerts_of(db, UNRESOLVABLE_ALERT)
    assert sorted(alert["user_id"] for alert in alerts) == sorted(["member-a", ADMIN])
    assert {alert["count"] for alert in alerts} == {2}
    assert {alert["context"]["exchange"] for alert in alerts} == {"binance"}


@pytest.mark.asyncio
async def test_a_legacy_order_without_an_exchange_resolves_through_the_operator_adapter():
    db = await fresh_db()
    await seed_unknown(db, user_id="member-a", client_order_id="legacy-1", exchange=None)
    loader = SpyLoader({})
    service, operator_exchange = operator_service(db, FakeExchange(post_outcome=None, get_outcome=FakeResponse(200, FILLED_LEGACY)))
    resolver = UnknownOrderResolverV2(db, service, loader)

    results = await resolver.resolve_all(datetime.now(UTC))

    assert [result["status"] for result in results] == ["filled"], results
    assert operator_exchange.gets == [f"{service.adapter.base_url}/orders/client:legacy-1"]
    assert operator_exchange.posts == []
    assert loader.calls == []
    assert {(entry["exchange"], entry["trade_id"]) for entry in live_entries(db)} == {("coinbase_exchange_v2", "order:ex-legacy-1")}
    assert active_halts(db, "member-a") == []


@pytest.mark.asyncio
async def test_a_new_live_order_records_the_exchange_that_places_it(monkeypatch):
    exchange = FakeExchange(post_outcome=TimeoutError("read timed out after the request was sent"))
    fake_db, service = build_service(monkeypatch, exchange)

    await place_buy(fake_db, service)

    first = fake_db.live_order_transitions.docs[0]
    assert first["metadata"]["exchange"] == "coinbase_exchange_v2"
    assert await service.order_exchange(first["order_id"]) == "coinbase_exchange_v2"
    assert (await LiveOrderStateServiceV2(fake_db).verify_chain(first["order_id"]))["status"] == "ok"


@pytest.mark.asyncio
async def test_one_members_failure_never_stops_the_others(monkeypatch):
    db = await fresh_db()
    order_a = await seed_unknown(db, user_id="member-a", client_order_id="m3-kraken-a")
    order_b = await seed_unknown(db, user_id="member-b", client_order_id=KRAKEN_CLIENT_ID)
    order_c = await seed_unknown(db, user_id="member-c", client_order_id="m3-kraken-c")
    loader = SpyLoader(
        {("member-a", "kraken"): "kraken_market_buy", ("member-b", "kraken"): "kraken_market_buy"},
        errors={("member-c", "kraken"): RuntimeError(f"unexpected {LEAK}")},
    )
    service, _ = operator_service(db)
    real_resolve = service.resolve_unknown

    async def crashing_for_a(user_id, live_order_id, **kwargs):
        if user_id == "member-a":
            raise ZeroDivisionError(f"crash {LEAK}")
        return await real_resolve(user_id, live_order_id, **kwargs)

    monkeypatch.setattr(service, "resolve_unknown", crashing_for_a)
    resolver = UnknownOrderResolverV2(db, service, loader)

    results = await resolver.resolve_all(datetime.now(UTC))

    by_order = {result["live_order_id"]: result for result in results}
    assert (by_order[order_a]["resolution"], by_order[order_a]["error"]) == ("error", "ZeroDivisionError")
    assert by_order[order_b]["status"] == "filled"
    assert (by_order[order_c]["resolution"], by_order[order_c]["error"]) == ("credential_unavailable", "RuntimeError")
    assert await state_of(db, order_a) == "submit_unknown"
    assert await state_of(db, order_c) == "submit_unknown"
    assert all(fake.closed for fake in loader.exchanges)  # member-a's adapter is closed even though its resolve crashed
    assert_no_leak(db, results)


@pytest.mark.asyncio
async def test_fills_that_fall_short_leave_the_order_unresolved_with_an_admin_alert():
    db = await fresh_db()
    order_id = await seed_unknown(db, user_id="member-a", client_order_id=KRAKEN_CLIENT_ID)

    def one_trade_missing(responses):
        responses["fetch_my_trades"] = responses["fetch_my_trades"][:1]

    loader = SpyLoader({("member-a", "kraken"): "kraken_market_buy"}, patches={("member-a", "kraken"): one_trade_missing})
    resolver = UnknownOrderResolverV2(db, operator_service(db)[0], loader)

    results = await resolver.resolve_all(later(16))

    assert [(result["status"], result["resolution"]) for result in results] == [("submit_unknown", "fills_incomplete")]
    assert await state_of(db, order_id) == "submit_unknown"
    assert live_entries(db) == []  # never booked partially
    assert len(active_halts(db, "member-a")) == 1
    assert [alert["user_id"] for alert in alerts_of(db, "live_order_fills_incomplete")] == [ADMIN]


@pytest.mark.asyncio
async def test_operator_fills_of_another_side_are_not_booked():
    db = await fresh_db()
    # The order was a SELL; the exchange answers with a filled BUY under its client order id.
    order_id = await seed_unknown(db, user_id="member-a", client_order_id="legacy-sell-1", exchange=None, side="SELL")
    service, _ = operator_service(db, FakeExchange(post_outcome=None, get_outcome=FakeResponse(200, FILLED_LEGACY)))
    resolver = UnknownOrderResolverV2(db, service, SpyLoader({}))

    results = await resolver.resolve_all(datetime.now(UTC))

    assert [(result["status"], result["resolution"]) for result in results] == [("submit_unknown", "fills_incomplete")]
    assert await state_of(db, order_id) == "submit_unknown"
    assert live_entries(db) == []
    assert [alert["user_id"] for alert in alerts_of(db, "live_order_fills_incomplete")] == [ADMIN]


@pytest.mark.asyncio
async def test_an_order_still_open_at_the_exchange_is_left_for_the_next_run():
    db = await fresh_db()
    order_id = await seed_unknown(db, user_id="member-a", client_order_id=KRAKEN_CLIENT_ID)

    def still_open(responses):
        order = responses["fetch_closed_orders"][0]
        responses["fetch_closed_orders"] = []
        responses["fetch_open_orders"] = [{**order, "status": "open", "filled": 0.0, "average": None}]
        responses["fetch_my_trades"] = []

    loader = SpyLoader({("member-a", "kraken"): "kraken_market_buy"}, patches={("member-a", "kraken"): still_open})
    resolver = UnknownOrderResolverV2(db, operator_service(db)[0], loader)

    results = await resolver.resolve_all(later(60))

    assert [(result["status"], result["resolution"]) for result in results] == [("submit_unknown", "still_open")]
    assert await state_of(db, order_id) == "submit_unknown"
    assert len(active_halts(db, "member-a")) == 1


@pytest.mark.asyncio
async def test_the_api_process_cannot_resolve_a_member_key_order_and_leaves_it_unknown():
    db = await fresh_db()
    order_id = await seed_unknown(db, user_id="member-a", client_order_id=KRAKEN_CLIENT_ID)
    service, operator_exchange = operator_service(db)

    manual = await service.resolve_unknown("member-a", order_id, now=later(16))
    wrong = await service.resolve_unknown("member-a", order_id, adapter=CcxtAdapterV2("coinbase_advanced", API_KEY, API_SECRET, exchange_factory=lambda *args: object()), now=later(16))

    for result in (manual, wrong):
        assert (result["status"], result["resolution"]) == ("submit_unknown", "no_adapter")
    assert operator_exchange.gets == []  # the operator adapter never answers for a member's order
    assert await state_of(db, order_id) == "submit_unknown"


@pytest.mark.asyncio
async def test_the_operator_adapter_looks_orders_up_as_order_results():
    def adapter_with(get_outcome):
        exchange = FakeExchange(post_outcome=None, get_outcome=get_outcome)
        return CoinbaseLiveExecutionAdapterV2(api_key="key", api_secret="c2VjcmV0", passphrase="pass", session_factory=exchange.session_factory, max_retries=0)

    filled = await adapter_with(FakeResponse(200, FILLED_LEGACY)).fetch_order_by_client_id("legacy-1", "BTC-USD")
    assert (filled.order_id, filled.client_order_id, filled.status, filled.filled_base) == ("ex-legacy-1", "legacy-1", "filled", 0.0002)
    [fill] = filled.fills
    assert (fill.exchange, fill.trade_id, fill.side, fill.quote_cost, fill.fee_amount, fill.fee_currency) == (
        "coinbase_exchange_v2",
        "order:ex-legacy-1",
        "BUY",
        10.0,
        0.01,
        "USD",
    )
    assert fill.price == pytest.approx(50000.0)
    assert await adapter_with(FakeResponse(404, {"message": "NotFound"})).fetch_order_by_client_id("legacy-1", "BTC-USD") is None
    with pytest.raises(CoinbaseLiveExecutionError):
        await adapter_with(FakeResponse(503, {"message": "unavailable"})).fetch_order_by_client_id("legacy-1", "BTC-USD")
    pending = await adapter_with(FakeResponse(200, {**FILLED_LEGACY, "status": "pending", "filled_size": "0"})).fetch_order_by_client_id("legacy-1", "BTC-USD")
    assert (pending.status, pending.fills) == ("open", [])
    failed = await adapter_with(FakeResponse(200, {**FILLED_LEGACY, "status": "failed", "filled_size": "0"})).fetch_order_by_client_id("legacy-1", "BTC-USD")
    assert (failed.status, failed.fills) == ("rejected", [])
    with pytest.raises(CoinbaseLiveExecutionError):
        await adapter_with(FakeResponse(200, {**FILLED_LEGACY, "client_oid": "someone-else"})).fetch_order_by_client_id("legacy-1", "BTC-USD")


@pytest.mark.asyncio
@pytest.mark.parametrize("startup_fails", [False, True], ids=["startup_resolves", "startup_resolve_fails"])
async def test_the_worker_resolves_unknown_orders_before_the_bot_manager_starts(monkeypatch, startup_fails):
    import worker

    events: list[str] = []

    class FakeResolver:
        async def resolve_all(self, now):
            events.append("resolve")
            if startup_fails:
                raise RuntimeError(f"mongo down {LEAK}")
            return []

    class FakeManager:
        def __init__(self, database, health=None):
            self.running = True

        async def start_manager(self):
            events.append("manager")
            await asyncio.Event().wait()

        async def stop_manager(self):
            events.append("manager_stopped")

    class FakeSweep:
        def __init__(self, database):
            pass

        async def run_forever(self, stop_requested):
            await asyncio.Event().wait()

    monkeypatch.setattr(worker, "BotManager", FakeManager)
    monkeypatch.setattr(worker, "CredentialSweepV2", FakeSweep)
    monkeypatch.setattr(worker, "build_credential_health", lambda database: None)
    monkeypatch.setattr(worker, "build_unknown_order_resolver", lambda database: FakeResolver())
    monkeypatch.setattr(worker, "client", types.SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(worker, "signal", types.SimpleNamespace())

    task = asyncio.create_task(worker.run_worker())
    for _ in range(200):
        await asyncio.sleep(0.01)
        if "manager" in events:
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert events[:2] == ["resolve", "manager"]


@pytest.mark.asyncio
async def test_the_worker_resolves_every_five_minutes_and_a_failed_pass_never_stops_it(caplog):
    import worker

    caplog.set_level(logging.DEBUG)
    calls: list[datetime] = []

    class FlakyResolver:
        async def resolve_all(self, now):
            calls.append(now)
            if len(calls) == 1:
                raise RuntimeError(f"boom {LEAK}")
            return []

    await asyncio.wait_for(worker.run_unknown_order_resolver(FlakyResolver(), lambda: len(calls) >= 2, interval=0), timeout=5)

    assert len(calls) == 2
    assert RESOLVE_INTERVAL_SECONDS == 300
    assert inspect.signature(worker.run_unknown_order_resolver).parameters["interval"].default == RESOLVE_INTERVAL_SECONDS
    assert LEAK not in caplog.text


# -- M3 task 8 carry-overs from the task 7 review ------------------------------------------------------------------

INCONCLUSIVE_ALERT = "live_order_unknown_lookup_inconclusive"


def test_ccxt_exchanges_get_an_explicit_ten_second_timeout():
    configs: list[dict] = []

    def factory(ccxt_id, config):
        configs.append(config)
        return FakeCcxtExchange(ccxt_id, config, {})

    for exchange_id in ("kraken", "coinbase_advanced"):
        CcxtAdapterV2(exchange_id, API_KEY, API_SECRET, exchange_factory=factory)

    assert [config["timeout"] for config in configs] == [10000, 10000]


class SlowLookupLoader(SpyLoader):
    """A SpyLoader whose adapters take far longer to look an order up than the resolver's budget."""

    async def adapter_for(self, user_id: str, exchange: str):
        adapter = await super().adapter_for(user_id, exchange)

        async def slow_lookup(client_order_id, symbol):
            await asyncio.sleep(10)
            raise AssertionError("the lookup was not bounded")

        adapter.fetch_order_by_client_id = slow_lookup
        return adapter


@pytest.mark.asyncio
async def test_a_lookup_over_the_budget_leaves_the_order_unknown_and_releases_the_lock(monkeypatch, caplog):
    import services.live_trading_service_v2 as live_module
    from services.live_limits_v2 import LIMITS_LOCK_TTL_SECONDS, LiveLimitsServiceV2

    caplog.set_level(logging.DEBUG)
    assert live_module.RESOLVE_LOOKUP_BUDGET_SECONDS == 45
    assert live_module.RESOLVE_LOOKUP_BUDGET_SECONDS < LIMITS_LOCK_TTL_SECONDS
    monkeypatch.setattr(live_module, "RESOLVE_LOOKUP_BUDGET_SECONDS", 0.05)
    db = await fresh_db()
    order_id = await seed_unknown(db, user_id="member-a", client_order_id=KRAKEN_CLIENT_ID)
    loader = SlowLookupLoader({("member-a", "kraken"): "kraken_market_buy"})
    resolver = UnknownOrderResolverV2(db, operator_service(db)[0], loader)

    results = await asyncio.wait_for(resolver.resolve_all(later(16)), timeout=5)

    assert [(result["status"], result["resolution"]) for result in results] == [("submit_unknown", "lookup_timeout")], results
    assert await state_of(db, order_id) == "submit_unknown"  # never failed, never re-submitted
    assert len(active_halts(db, "member-a")) == 1
    assert live_entries(db) == []
    assert loader.created == []
    assert all(fake.closed for fake in loader.exchanges)
    assert db.execution_locks.docs == []
    lock = await LiveLimitsServiceV2(db, bid_for=None).acquire_lock("member-a")
    assert lock["acquired"] is True  # the next order or pass gets the member's lock at once
    assert any(audit.get("status") == "resolve_lookup_failed" and audit.get("error", "").startswith("TimeoutError") for audit in db.live_order_audits.docs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("member", "exchange", "client_order_id", "fixture", "failures"),
    [
        # Coinbase Advanced cannot prove a miss: the lookup stays inconclusive however often it runs.
        ("member-b", "coinbase_advanced", "m3-coinbase-not-listed", "coinbase_market_buy", None),
        ("member-a", "kraken", KRAKEN_CLIENT_ID, "kraken_market_buy", {"fetch_open_orders": ccxt.NetworkError(f"connection reset {LEAK}")}),
    ],
    ids=["coinbase_inconclusive", "kraken_unavailable"],
)
async def test_an_inconclusive_lookup_past_fifteen_minutes_alerts_the_member_and_admins_hourly(caplog, member, exchange, client_order_id, fixture, failures):
    caplog.set_level(logging.DEBUG)
    db = await fresh_db()
    order_id = await seed_unknown(db, user_id=member, client_order_id=client_order_id, exchange=exchange)
    loader = SpyLoader({(member, exchange): fixture}, failures={(member, exchange): failures} if failures else None)
    resolver = UnknownOrderResolverV2(db, operator_service(db)[0], loader)

    early = await resolver.resolve_all(later(5))

    assert [result["resolution"] for result in early] == ["lookup_failed"]
    assert alerts_of(db, INCONCLUSIVE_ALERT) == []

    first = await resolver.resolve_all(later(16))
    second = await resolver.resolve_all(later(20))

    for results in (first, second):
        assert [(result["status"], result["resolution"]) for result in results] == [("submit_unknown", "lookup_failed")]
    assert await state_of(db, order_id) == "submit_unknown"
    alerts = alerts_of(db, INCONCLUSIVE_ALERT)
    assert sorted(alert["user_id"] for alert in alerts) == sorted([member, ADMIN])
    assert {alert["severity"] for alert in alerts} == {"critical"}
    assert {alert["count"] for alert in alerts} == {2}  # deduplicated within the hour
    assert all(alert["context"] == {"live_order_id": order_id} for alert in alerts)  # the order id only
    assert all(order_id in alert["message"] for alert in alerts)
    assert_no_leak(db, early, first, second, caplog=caplog)
