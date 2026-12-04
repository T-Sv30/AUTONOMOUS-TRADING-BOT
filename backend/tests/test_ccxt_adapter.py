"""M3 task 3: the ExchangeAdapter interface, the ccxt adapter (replayed fixtures, no live exchange) and the paper adapter."""

import copy
import json
import logging
import traceback
from pathlib import Path

import ccxt
import pytest
from test_live_fill_recorder import indexed_db, live_entries
from test_phase3_paper_execution_engine import FixedMarketData

from services.ccxt_adapter_v2 import SUPPORTED, CcxtAdapterV2
from services.exchange_adapter_v2 import (
    AdapterAuthError,
    AdapterError,
    AdapterUnavailable,
    AdapterUnknownOutcome,
    Candle,
    ExchangeAdapter,
    ExchangeFill,
    OrderResult,
    Ticker,
)
from services.live_fill_recorder_v2 import ExchangeFill as RecorderExchangeFill
from services.live_fill_recorder_v2 import LiveFillRecorderV2, LiveLedgerError
from services.paper_execution_adapter_v2 import PaperExecutionAdapterV2, PaperExecutionConfig

FIXTURES = Path(__file__).parent / "fixtures"
API_KEY = "organizations/fake-org/apiKeys/fake-key-3e8d"
API_SECRET = "FAKE-CCXT-SECRET-5d1c0e"
BUYS = ["coinbase_market_buy", "kraken_market_buy"]
PARTIALS = ["coinbase_partial_fill", "kraken_partial_fill"]


def load(name: str) -> dict:
    return json.loads((FIXTURES / f"ccxt_{name}.json").read_text())


class FakeCcxtExchange:
    """Stands in for a ccxt.async_support exchange: replays a fixture's responses and records every call."""

    def __init__(self, ccxt_id: str, config: dict, responses: dict, failures: dict | None = None):
        self.ccxt_id = ccxt_id
        self.config = config
        self.responses = responses
        self.failures = failures or {}
        self.calls: list[tuple[str, tuple]] = []
        self.closed = False

    async def _replay(self, name: str, *args):
        self.calls.append((name, args))
        if name in self.failures:
            raise self.failures[name]
        return copy.deepcopy(self.responses[name])

    def called(self, name: str) -> list[tuple]:
        return [args for called, args in self.calls if called == name]

    async def load_markets(self, reload=False, params=None):
        return await self._replay("load_markets")

    async def create_order(self, symbol, type, side, amount, price=None, params=None):
        return await self._replay("create_order", symbol, type, side, amount, price, params)

    async def fetch_order(self, id, symbol=None, params=None):
        return await self._replay("fetch_order", id, symbol)

    async def fetch_my_trades(self, symbol=None, since=None, limit=None, params=None):
        return await self._replay("fetch_my_trades", symbol, since, limit, params)

    async def fetch_orders(self, symbol=None, since=None, limit=None, params=None):
        return await self._replay("fetch_orders", symbol, since, limit, params)

    async def fetch_open_orders(self, symbol=None, since=None, limit=None, params=None):
        return await self._replay("fetch_open_orders", symbol, since, limit, params)

    async def fetch_closed_orders(self, symbol=None, since=None, limit=None, params=None):
        return await self._replay("fetch_closed_orders", symbol, since, limit, params)

    async def fetch_ticker(self, symbol, params=None):
        return await self._replay("fetch_ticker", symbol)

    async def fetch_ohlcv(self, symbol, timeframe="1m", since=None, limit=None, params=None):
        return await self._replay("fetch_ohlcv", symbol, timeframe, since, limit)

    async def fetch_balance(self, params=None):
        return await self._replay("fetch_balance")

    async def cancel_order(self, id, symbol=None, params=None):
        return await self._replay("cancel_order", id, symbol)

    async def close(self):
        self.closed = True


def build(fixture_name: str, failures: dict | None = None) -> tuple[CcxtAdapterV2, FakeCcxtExchange, dict]:
    fixture = load(fixture_name)
    made: dict[str, FakeCcxtExchange] = {}

    def factory(ccxt_id: str, config: dict) -> FakeCcxtExchange:
        made["exchange"] = FakeCcxtExchange(ccxt_id, config, fixture["responses"], failures)
        return made["exchange"]

    adapter = CcxtAdapterV2(fixture["adapter_exchange_id"], API_KEY, API_SECRET, exchange_factory=factory)
    return adapter, made["exchange"], fixture


async def place(adapter: CcxtAdapterV2, fixture: dict) -> OrderResult:
    request = fixture["request"]
    sizes = {key: request[key] for key in ("quote_usd", "base_units") if key in request}
    return await adapter.create_market_order(request["symbol"], request["side"], client_order_id=request["client_order_id"], **sizes)


def assert_clean(error: BaseException) -> None:
    """No credential and no chained exchange exception in the error, its repr or its formatted traceback."""
    rendered = "".join(traceback.format_exception(error)) + repr(error) + str(error)
    assert API_SECRET not in rendered
    assert API_KEY not in rendered
    assert error.__cause__ is None
    assert error.__context__ is None


@pytest.mark.asyncio
@pytest.mark.parametrize("fixture_name", BUYS)
async def test_market_buy_maps_to_filled_order_result_with_fills(fixture_name):
    adapter, exchange, fixture = build(fixture_name)
    expected = fixture["expected"]

    result = await place(adapter, fixture)

    assert exchange.ccxt_id == fixture["ccxt_exchange_id"]
    assert exchange.config == {"apiKey": API_KEY, "secret": API_SECRET, "enableRateLimit": True, "timeout": 10000}
    assert isinstance(result, OrderResult)
    assert result.status == "filled"
    assert result.order_id == expected["order_id"]
    assert result.client_order_id == fixture["request"]["client_order_id"]
    assert result.filled_base == pytest.approx(expected["filled_base"])
    assert result.average_price == pytest.approx(expected["average_price"])
    # Only this order's trades, from the account's recent trades.
    assert [fill.trade_id for fill in result.fills] == expected["trade_ids"]
    assert sum(fill.base_units for fill in result.fills) == pytest.approx(result.filled_base)
    for fill in result.fills:
        assert isinstance(fill, RecorderExchangeFill)
        assert fill.exchange == fixture["adapter_exchange_id"]
        assert fill.order_id == expected["order_id"]
        assert fill.client_order_id == fixture["request"]["client_order_id"]
        assert (fill.symbol, fill.side, fill.fee_currency) == ("BTC-USD", "BUY", "USD")
        assert fill.quote_cost == pytest.approx(fill.price * fill.base_units)


@pytest.mark.asyncio
@pytest.mark.parametrize("fixture_name", PARTIALS)
async def test_partial_fill_maps_to_partially_filled(fixture_name):
    adapter, exchange, fixture = build(fixture_name)
    expected = fixture["expected"]

    result = await place(adapter, fixture)

    assert result.status == "partially_filled"
    assert result.filled_base == pytest.approx(expected["filled_base"])
    assert result.average_price == pytest.approx(expected["average_price"])
    assert [fill.trade_id for fill in result.fills] == expected["trade_ids"]
    assert result.fills[0].side == "SELL"
    [(symbol, order_type, side, amount, price, params)] = exchange.called("create_order")
    assert (symbol, order_type, side, amount, price) == ("BTC/USD", "market", "sell", 0.002, None)
    assert "cost" not in params


@pytest.mark.asyncio
@pytest.mark.parametrize("error_class", [ccxt.AuthenticationError, ccxt.PermissionDenied])
async def test_auth_error_maps_to_adapter_auth_error_and_secret_not_in_message(error_class, caplog):
    caplog.set_level(logging.DEBUG)
    leaky = error_class(f'coinbase {{"error":"unauthorized","key":"{API_KEY}","secret":"{API_SECRET}"}}')
    adapter, exchange, fixture = build("coinbase_market_buy", failures={"fetch_balance": leaky, "load_markets": leaky})

    with pytest.raises(AdapterAuthError) as balances:
        await adapter.fetch_balances()
    assert_clean(balances.value)
    assert balances.value.error_class == error_class.__name__

    # A refused key before the order request: an auth error, and nothing was sent.
    with pytest.raises(AdapterAuthError) as order:
        await place(adapter, fixture)
    assert_clean(order.value)
    assert exchange.called("create_order") == []

    assert API_SECRET not in repr(adapter) and API_KEY not in repr(adapter)
    assert API_SECRET not in caplog.text and API_KEY not in caplog.text


@pytest.mark.asyncio
async def test_timeout_before_send_is_unavailable_and_after_send_is_unknown_outcome(caplog):
    caplog.set_level(logging.DEBUG)
    timeout = ccxt.RequestTimeout(f"coinbase GET https://api.coinbase.com/api/v3/brokerage?secret={API_SECRET} timed out")

    adapter, exchange, fixture = build("coinbase_market_buy", failures={"load_markets": timeout})
    with pytest.raises(AdapterUnavailable) as before:
        await place(adapter, fixture)
    assert exchange.called("create_order") == []
    assert_clean(before.value)

    adapter, exchange, fixture = build("coinbase_market_buy", failures={"create_order": timeout})
    with pytest.raises(AdapterUnknownOutcome) as during:
        await place(adapter, fixture)
    assert len(exchange.called("create_order")) == 1
    assert_clean(during.value)

    # The order went out; reading it back failed. Still unknown, never a retryable "unavailable".
    adapter, exchange, fixture = build("coinbase_market_buy", failures={"fetch_order": ccxt.ExchangeNotAvailable(API_SECRET)})
    with pytest.raises(AdapterUnknownOutcome) as after:
        await place(adapter, fixture)
    assert not isinstance(after.value, AdapterUnavailable)
    assert_clean(after.value)
    assert API_SECRET not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("error_class", [ccxt.AuthenticationError, ccxt.PermissionDenied])
@pytest.mark.parametrize("operation", ["create_order", "fetch_order"])
async def test_auth_error_from_create_order_is_recognisable_as_an_auth_error(error_class, operation, caplog):
    """Batch B gate I1: a key revoked mid-day fails at the order itself. The error stays an unknown outcome (halt and
    resolve by lookup, never re-submitted) and is also an AdapterAuthError, so the caller can suspend the key."""
    caplog.set_level(logging.DEBUG)
    leaky = error_class(f'coinbase {{"error":"PERMISSION_DENIED","key":"{API_KEY}","secret":"{API_SECRET}"}}')
    adapter, exchange, fixture = build("coinbase_market_buy", failures={operation: leaky})

    with pytest.raises(AdapterUnknownOutcome) as raised:
        await place(adapter, fixture)

    assert isinstance(raised.value, AdapterAuthError)
    assert not isinstance(raised.value, AdapterUnavailable)
    assert raised.value.error_class == error_class.__name__
    assert len(exchange.called("create_order")) == 1
    assert_clean(raised.value)
    assert API_SECRET not in caplog.text and API_KEY not in caplog.text

    # Any other failure after the send stays a plain unknown outcome, never an auth error.
    adapter, exchange, fixture = build("coinbase_market_buy", failures={operation: ccxt.RequestTimeout(API_SECRET)})
    with pytest.raises(AdapterUnknownOutcome) as other:
        await place(adapter, fixture)
    assert not isinstance(other.value, AdapterAuthError)


@pytest.mark.asyncio
@pytest.mark.parametrize("error_class", [ccxt.NetworkError, ccxt.ExchangeNotAvailable, ccxt.RateLimitExceeded, ccxt.RequestTimeout])
async def test_network_errors_on_reads_map_to_unavailable(error_class):
    adapter, _, _ = build("coinbase_market_data", failures={"fetch_ticker": error_class(API_SECRET)})

    with pytest.raises(AdapterUnavailable) as raised:
        await adapter.fetch_ticker("BTC-USD")
    assert_clean(raised.value)


@pytest.mark.asyncio
async def test_other_exchange_errors_map_to_a_clean_adapter_error():
    adapter, _, _ = build("coinbase_market_data", failures={"cancel_order": ccxt.OrderNotFound(API_SECRET)})

    with pytest.raises(AdapterError) as raised:
        await adapter.cancel_order("missing", "BTC-USD")
    assert type(raised.value) is AdapterError
    assert raised.value.error_class == "OrderNotFound"
    assert_clean(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(("fixture_name", "field"), [("coinbase_market_buy", "client_order_id"), ("kraken_market_buy", "cl_ord_id")])
async def test_client_order_id_is_sent_in_the_exchange_specific_field(fixture_name, field):
    adapter, exchange, fixture = build(fixture_name)
    client_order_id = fixture["request"]["client_order_id"]

    await place(adapter, fixture)

    assert fixture["client_order_id_field"] == field
    [(symbol, order_type, side, amount, price, params)] = exchange.called("create_order")
    assert (symbol, order_type, side, price) == ("BTC/USD", "market", "buy", None)
    assert params == {field: client_order_id, "cost": 25.0}
    assert amount == 25.0


@pytest.mark.asyncio
@pytest.mark.parametrize("fixture_name", BUYS)
async def test_lookup_by_client_order_id_finds_the_order(fixture_name):
    adapter, exchange, fixture = build(fixture_name)
    client_order_id = fixture["request"]["client_order_id"]

    found = await adapter.fetch_order_by_client_id(client_order_id, "BTC-USD")

    assert found is not None
    assert (found.order_id, found.status, found.client_order_id) == (fixture["expected"]["order_id"], "filled", client_order_id)
    assert [fill.trade_id for fill in found.fills] == fixture["expected"]["trade_ids"]
    assert exchange.called("create_order") == []
    # Task 7 carry-over 2: the trade read starts at the order's own time, not at one default page of recent trades.
    listed = [order for key in ("fetch_orders", "fetch_open_orders", "fetch_closed_orders") for order in fixture["responses"].get(key, [])]
    order_time = next(order["timestamp"] for order in listed if order["clientOrderId"] == client_order_id)
    assert order_time is not None
    assert exchange.called("fetch_my_trades")[-1][1] == order_time
    if fixture_name.startswith("kraken"):
        assert exchange.called("fetch_closed_orders")[0][3] == {"cl_ord_id": client_order_id}
        assert exchange.called("fetch_open_orders")[0][3] == {"cl_ord_id": client_order_id}
        # Kraken filters on cl_ord_id server-side across open and closed orders: an empty answer is a real "never placed".
        exchange.responses["fetch_open_orders"] = []
        exchange.responses["fetch_closed_orders"] = []
        missing = await adapter.fetch_order_by_client_id("never-sent", "BTC-USD")
        assert missing is None


@pytest.mark.asyncio
async def test_a_kraken_lookup_whose_server_filter_was_not_applied_is_inconclusive_not_none():
    """Task 7 carry-over 3: Kraken listing an order under another client order id means its cl_ord_id filter was not
    applied, so a miss proves nothing: that is inconclusive (AdapterUnavailable), never None."""
    adapter, exchange, fixture = build("kraken_market_buy")

    with pytest.raises(AdapterUnavailable) as raised:
        await adapter.fetch_order_by_client_id("never-sent", "BTC-USD")
    assert "client_order_id lookup inconclusive" in str(raised.value)
    assert_clean(raised.value)

    # Also when the requested order is listed among others: the list is not the filtered one.
    client_order_id = fixture["request"]["client_order_id"]
    listed = [*exchange.responses["fetch_open_orders"], *exchange.responses["fetch_closed_orders"]]
    stranger = {**copy.deepcopy(listed[0]), "id": "OTHER-ORDER-1", "clientOrderId": "someone-elses-order"}
    exchange.responses["fetch_closed_orders"] = [*exchange.responses["fetch_closed_orders"], stranger]
    with pytest.raises(AdapterUnavailable):
        await adapter.fetch_order_by_client_id(client_order_id, "BTC-USD")
    assert exchange.called("create_order") == []


@pytest.mark.asyncio
async def test_a_coinbase_lookup_that_misses_the_client_order_id_is_inconclusive_not_none():
    # Coinbase lists only a bounded page of recent orders, so a miss there does not prove the order was never placed.
    # None would let resolve_unknown mark it failed and release the halt; inconclusive keeps it unknown and halted.
    adapter, exchange, _ = build("coinbase_market_buy")

    with pytest.raises(AdapterUnavailable) as raised:
        await adapter.fetch_order_by_client_id("never-sent", "BTC-USD")

    assert "client_order_id lookup inconclusive" in str(raised.value)
    assert_clean(raised.value)
    assert exchange.called("create_order") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("fixture_name", BUYS)
async def test_the_same_trade_from_the_order_and_from_fetch_fills_books_once(fixture_name):
    adapter, _, fixture = build(fixture_name)
    result = await place(adapter, fixture)

    fetched = await adapter.fetch_fills(result.order_id, "BTC-USD", client_order_id=fixture["request"]["client_order_id"])

    assert [fill.trade_id for fill in fetched] == [fill.trade_id for fill in result.fills]
    db = await indexed_db()
    recorder = LiveFillRecorderV2(db)
    for fill in [*result.fills, *fetched]:
        await recorder.record("user-1", fill, live_order_id="live-1")
    assert len(live_entries(db)) == 2 * len(result.fills)  # BUY_FILL and FEE per trade, once
    assert {entry["trade_id"] for entry in live_entries(db)} == set(fixture["expected"]["trade_ids"])


@pytest.mark.asyncio
@pytest.mark.parametrize("fixture_name", BUYS)
async def test_fetch_fills_carry_the_client_order_id_so_a_synthetic_booking_refuses_them(fixture_name):
    """Task 7 carry-over 1: an order booked under a synthetic client_order: id refuses the same order's real trades
    from fetch_fills, instead of booking its fill twice."""
    adapter, exchange, fixture = build(fixture_name)
    client_order_id = fixture["request"]["client_order_id"]

    fetched = await adapter.fetch_fills(fixture["expected"]["order_id"], "BTC-USD", client_order_id=client_order_id)

    assert [fill.trade_id for fill in fetched] == fixture["expected"]["trade_ids"]
    assert {fill.client_order_id for fill in fetched} == {client_order_id}
    db = await indexed_db()
    recorder = LiveFillRecorderV2(db)
    units = sum(fill.base_units for fill in fetched)
    cost = sum(fill.quote_cost for fill in fetched)
    synthetic = ExchangeFill(
        exchange=adapter.adapter_name,
        trade_id=f"client_order:{client_order_id}",
        order_id=None,
        client_order_id=client_order_id,
        symbol="BTC-USD",
        side="BUY",
        price=cost / units,
        base_units=units,
        quote_cost=cost,
        fee_amount=0.0,
        fee_currency="USD",
        filled_at="2026-12-04T06:00:01+00:00",
    )
    await recorder.record("user-1", synthetic, live_order_id="live-1")

    for fill in fetched:
        with pytest.raises(LiveLedgerError):
            await recorder.record("user-1", fill, live_order_id="live-1")
    assert {entry["trade_id"] for entry in live_entries(db)} == {synthetic.trade_id}


@pytest.mark.asyncio
@pytest.mark.parametrize("fixture_name", BUYS)
async def test_fetch_fills_reads_trades_from_the_order_time_or_a_given_bound(fixture_name):
    """Task 7 carry-over 2: fetch_fills passes a since bound, the order's own time unless the caller gives one."""
    adapter, exchange, fixture = build(fixture_name)
    client_order_id = fixture["request"]["client_order_id"]
    order_id = fixture["expected"]["order_id"]

    await adapter.fetch_fills(order_id, "BTC-USD", client_order_id=client_order_id)
    assert exchange.called("fetch_my_trades")[-1][1] == fixture["responses"]["fetch_order"]["timestamp"]

    await adapter.fetch_fills(order_id, "BTC-USD", client_order_id=client_order_id, since_ms=1796363000000)
    assert exchange.called("fetch_my_trades")[-1][1] == 1796363000000

    with pytest.raises(ValueError):
        await adapter.fetch_fills(order_id, "BTC-USD", client_order_id="")
    assert exchange.called("create_order") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["short", "", None, "BUYSELL"])
async def test_a_trade_with_an_invalid_side_is_a_typed_adapter_error(side):
    """Task 7 carry-over 4: a trade whose side is not buy or sell is refused by the adapter as a malformed trade,
    not booked and halted on later by the ledger."""
    adapter, exchange, fixture = build("kraken_market_buy")
    exchange.responses["fetch_my_trades"][0]["side"] = side

    with pytest.raises(AdapterError) as raised:
        await adapter.fetch_fills(fixture["expected"]["order_id"], "BTC-USD", client_order_id=fixture["request"]["client_order_id"])

    assert "malformed trade" in str(raised.value)
    assert_clean(raised.value)


@pytest.mark.asyncio
async def test_a_lookup_whose_fills_do_not_add_up_is_a_typed_incomplete_error():
    """Task 7: the resolver tells fills that fall short (book nothing, alert admins) from a failed lookup."""
    from services.exchange_adapter_v2 import AdapterFillsIncomplete

    adapter, exchange, fixture = build("kraken_market_buy")
    exchange.responses["fetch_my_trades"] = exchange.responses["fetch_my_trades"][:1]

    with pytest.raises(AdapterFillsIncomplete):
        await adapter.fetch_order_by_client_id(fixture["request"]["client_order_id"], "BTC-USD")


@pytest.mark.asyncio
async def test_fills_that_do_not_add_up_leave_the_outcome_unknown():
    adapter, exchange, fixture = build("coinbase_market_buy")
    exchange.responses["fetch_my_trades"] = exchange.responses["fetch_my_trades"][:1]

    with pytest.raises(AdapterUnknownOutcome):
        await place(adapter, fixture)


@pytest.mark.asyncio
async def test_market_data_balances_open_orders_cancel_and_close():
    adapter, exchange, _ = build("coinbase_market_data")

    ticker = await adapter.fetch_ticker("BTC-USD")
    candles = await adapter.fetch_candles("BTC-USD", "1m", 2)
    balances = await adapter.fetch_balances()
    open_orders = await adapter.fetch_open_orders("BTC-USD")
    await adapter.cancel_order("1a2b3c4d-0009-4c6e-9f00-00000000b009", "BTC-USD")

    assert ticker == Ticker(bid=49995.5, ask=50004.5, last=50001.0, at="2026-12-04T06:00:00.000Z")
    assert candles[0] == Candle(at="2026-12-04T05:59:00+00:00", open=49990.0, high=50010.0, low=49980.0, close=50000.0, volume=1.25)
    assert exchange.called("fetch_ohlcv") == [("BTC/USD", "1m", None, 2)]
    assert balances == {"BTC": 0.01, "USD": 125.0}
    assert open_orders == [
        {
            "order_id": "1a2b3c4d-0009-4c6e-9f00-00000000b009",
            "client_order_id": "m3-coinbase-open-9",
            "symbol": "BTC-USD",
            "side": "SELL",
            "type": "market",
            "status": "open",
            "amount": 0.002,
            "filled_base": 0.0,
            "average_price": None,
        }
    ]
    assert exchange.called("cancel_order") == [("1a2b3c4d-0009-4c6e-9f00-00000000b009", "BTC/USD")]

    await adapter.close()
    await adapter.close()
    assert exchange.closed is True
    with pytest.raises(AdapterError):
        await adapter.fetch_ticker("BTC-USD")


@pytest.mark.asyncio
async def test_order_sizes_are_validated_before_anything_is_sent():
    adapter, exchange, _ = build("coinbase_market_buy")

    with pytest.raises(ValueError):
        await adapter.create_market_order("BTC-USD", "BUY", quote_usd=10.0, base_units=0.1, client_order_id="c-1")
    with pytest.raises(ValueError):
        await adapter.create_market_order("BTC-USD", "BUY", client_order_id="c-1")
    with pytest.raises(ValueError):
        await adapter.create_market_order("BTC-USD", "SELL", quote_usd=10.0, client_order_id="c-1")
    with pytest.raises(ValueError):
        await adapter.create_market_order("BTC-USD", "BUY", quote_usd=-1.0, client_order_id="c-1")
    with pytest.raises(ValueError):
        await adapter.create_market_order("BTC-USD", "HOLD", quote_usd=10.0, client_order_id="c-1")
    with pytest.raises(ValueError):
        await adapter.create_market_order("BTC-USD", "BUY", quote_usd=10.0, client_order_id="")
    assert exchange.calls == []


@pytest.mark.asyncio
async def test_only_allowlisted_exchanges_are_accepted_and_the_default_factory_rate_limits():
    assert SUPPORTED == {"coinbase_advanced", "kraken"}
    for exchange_id in ("coinbase", "binance", "COINBASE_ADVANCED", ""):
        with pytest.raises(ValueError):
            CcxtAdapterV2(exchange_id, API_KEY, API_SECRET)
    with pytest.raises(ValueError):
        CcxtAdapterV2("kraken", "", API_SECRET)

    # The real ccxt classes, built without any network call.
    for exchange_id, ccxt_id in (("coinbase_advanced", "coinbase"), ("kraken", "kraken")):
        adapter = CcxtAdapterV2(exchange_id, API_KEY, API_SECRET)
        assert adapter.exchange.id == ccxt_id
        assert adapter.exchange.enableRateLimit is True
        await adapter.close()


@pytest.mark.asyncio
async def test_paper_adapter_satisfies_the_protocol():
    paper = PaperExecutionAdapterV2(
        market_data=FixedMarketData(price=100.0, bid=99.5, ask=100.5),
        config=PaperExecutionConfig(fee_bps=10, min_notional_usd=5, partial_fill_threshold_usd=1000),
    )
    ccxt_adapter, _, _ = build("coinbase_market_buy")
    assert isinstance(paper, ExchangeAdapter)
    assert isinstance(ccxt_adapter, ExchangeAdapter)
    assert ExchangeFill is RecorderExchangeFill

    result = await paper.create_market_order("BTC-USD", "BUY", quote_usd=100.0, client_order_id="paper-buy-1")

    assert result.status == "filled"
    assert result.client_order_id == "paper-buy-1"
    assert result.filled_base == round(99.9 / 100.5, 12)
    assert result.average_price == 100.5
    [fill] = result.fills
    assert (fill.exchange, fill.symbol, fill.side, fill.fee_amount, fill.fee_currency) == ("paper_v2", "BTC-USD", "BUY", 0.1, "USD")
    assert fill.base_units == result.filled_base
    assert await paper.fetch_order_by_client_id("paper-buy-1", "BTC-USD") == result
    assert await paper.fetch_order_by_client_id("unknown", "BTC-USD") is None
    assert await paper.fetch_fills(result.order_id, "BTC-USD", client_order_id="paper-buy-1") == [fill]
    assert await paper.fetch_open_orders() == []
    assert await paper.fetch_balances() == {}
    ticker = await paper.fetch_ticker("BTC-USD")
    assert (ticker.bid, ticker.ask, ticker.last) == (99.5, 100.5, 100.0)
    await paper.cancel_order(result.order_id, "BTC-USD")

    sell = await paper.create_market_order("BTC-USD", "SELL", base_units=0.5, client_order_id="paper-sell-1")
    assert sell.status == "filled" and sell.fills[0].side == "SELL"
    with pytest.raises(ValueError):
        await paper.create_market_order("BTC-USD", "SELL", quote_usd=10.0, client_order_id="paper-sell-2")
    rejected = await paper.create_market_order("DOGE-USD", "BUY", quote_usd=10.0, client_order_id="paper-buy-2")
    assert (rejected.status, rejected.filled_base, rejected.fills, rejected.average_price) == ("rejected", 0.0, [], None)
