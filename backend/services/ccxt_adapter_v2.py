"""ExchangeAdapter over ccxt (pinned in requirements.txt) for Coinbase Advanced and Kraken.

The adapter holds one member's key for its own life only: the key goes into the ccxt exchange object and nowhere
else, and close() drops that object. No error, log line or repr of this adapter carries the key, the secret or
exchange error text: errors name the operation and the exception class.
"""

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Literal

import ccxt.async_support as ccxt_async
from ccxt.base import errors as ccxt_errors

from services.env_numbers_v2 import LIVE_ORDER_TIMEOUT_MAX_SECONDS, env_number
from services.exchange_adapter_v2 import (
    AdapterAuthError,
    AdapterAuthErrorAfterSend,
    AdapterError,
    AdapterFillsIncomplete,
    AdapterUnavailable,
    AdapterUnknownOutcome,
    Candle,
    ExchangeFill,
    OrderResult,
    OrderStatus,
    Ticker,
)
from services.live_fill_recorder_v2 import symbol_currencies

logger = logging.getLogger(__name__)

SUPPORTED = {"coinbase_advanced", "kraken"}
CCXT_EXCHANGE_IDS = {"coinbase_advanced": "coinbase", "kraken": "kraken"}
# The create-order request field each exchange takes the client order id in (ccxt 4.5.95 passes extra params
# through to the request: coinbase.create_order and kraken.create_order / order_request).
CLIENT_ORDER_ID_PARAMS = {"coinbase_advanced": "client_order_id", "kraken": "cl_ord_id"}
# A lookup that cannot prove an order was never placed raises this instead of returning None.
LOOKUP_INCONCLUSIVE_MESSAGE = "client_order_id lookup inconclusive"
# Fills must add up to the order's filled size within this, or the fills are incomplete.
FILL_SUM_TOLERANCE = 1e-9
# Every ccxt request gets an explicit time budget (milliseconds). The resolver looks orders up while holding the
# member's 60-second live_limits lock, so no single request may run unbounded.
CCXT_TIMEOUT_MS = 10000

ExchangeFactory = Callable[[str, dict[str, Any]], Any]


def default_exchange_factory(ccxt_id: str, config: dict[str, Any]) -> Any:
    return getattr(ccxt_async, ccxt_id)(config)


def _iso_from_ms(timestamp_ms: Any) -> str:
    return datetime.fromtimestamp(float(timestamp_ms) / 1000.0, tz=UTC).isoformat()


def _positive(value: Any) -> float:
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValueError("value must be a positive finite number")
    return number


class CcxtAdapterV2:
    """One exchange account through ccxt. Symbols in and out are BTC-USD style; ccxt sees BTC/USD."""

    def __init__(
        self,
        exchange_id: Literal["coinbase_advanced", "kraken"] | None = None,
        api_key: str | None = None,
        api_secret: str | None = None,
        *,
        exchange_factory: ExchangeFactory | None = None,
        exchange_client: Any | None = None,
        exchange_name: str | None = None,
    ):
        if exchange_client is not None:
            # Pre-built client form: the queued worker gets the ccxt client from CredentialLoaderV2 and
            # hands it in. No key or secret ever reaches this object; close() still drops the client.
            name = exchange_name or exchange_id
            if name not in SUPPORTED:
                raise ValueError(f"unsupported exchange {name!r}; supported: {sorted(SUPPORTED)}")
            self.exchange_id = name
            self.adapter_name = name
            self._exchange = exchange_client
            return
        if exchange_id not in SUPPORTED:
            raise ValueError(f"unsupported exchange {exchange_id!r}; supported: {sorted(SUPPORTED)}")
        if not api_key or not api_secret:
            raise ValueError("an api key and secret are required")
        self.exchange_id = exchange_id
        # The name live fills are booked under (LiveTradingServiceV2 books under adapter_name).
        self.adapter_name = exchange_id
        factory = exchange_factory or default_exchange_factory
        self._exchange = factory(
            CCXT_EXCHANGE_IDS[exchange_id],
            {"apiKey": api_key, "secret": api_secret, "enableRateLimit": True, "timeout": CCXT_TIMEOUT_MS},
        )

    def __repr__(self) -> str:
        return f"CcxtAdapterV2({self.exchange_id!r})"

    # -- plumbing -------------------------------------------------------------------------------------------

    @property
    def exchange(self) -> Any:
        if self._exchange is None:
            raise AdapterError(f"{self.exchange_id} adapter is closed")
        return self._exchange

    def _error(self, operation: str, exc: BaseException) -> AdapterError:
        name = type(exc).__name__
        if isinstance(exc, AdapterError):
            return exc
        if isinstance(exc, ccxt_errors.AuthenticationError):  # PermissionDenied and AccountSuspended included
            kind: type[AdapterError] = AdapterAuthError
        elif isinstance(exc, ccxt_errors.NetworkError | TimeoutError):  # ExchangeNotAvailable, RateLimitExceeded, RequestTimeout
            kind = AdapterUnavailable
        else:
            kind = AdapterError
        logger.warning("%s %s failed: %s", self.exchange_id, operation, name)
        return kind(f"{self.exchange_id} {operation} failed: {name}", error_class=name)

    async def _call(self, operation: str, method: Callable[..., Awaitable[Any]], *args: Any) -> Any:
        """Await one ccxt call and map its failure. The ccxt exception is not chained: its text stays out."""
        try:
            return await method(*args)
        except Exception as exc:  # noqa: BLE001 - every failure is mapped to an AdapterError
            error = self._error(operation, exc)
        raise error

    @staticmethod
    def _ccxt_symbol(symbol: str) -> str:
        base, quote = symbol_currencies(symbol)
        if not base or not quote:
            raise ValueError("symbol must look like BTC-USD")
        return f"{base}/{quote}"

    @staticmethod
    def _our_symbol(ccxt_symbol: Any) -> str:
        base, quote = symbol_currencies(str(ccxt_symbol or ""))
        return f"{base}-{quote}"

    @staticmethod
    def _side(side: str) -> str:
        lowered = str(side or "").lower()
        if lowered not in ("buy", "sell"):
            raise ValueError("side must be buy or sell")
        return lowered

    @staticmethod
    def _status(order: dict[str, Any], filled: float) -> OrderStatus:
        status = order.get("status")
        if status == "closed":
            return "filled"
        if status in ("canceled", "expired"):
            return "canceled"
        if status == "rejected":
            return "rejected"
        # open, None or anything new: not final.
        return "partially_filled" if filled > 0 else "open"

    def _fill(self, trade: dict[str, Any], client_order_id: str | None) -> ExchangeFill:
        try:
            trade_id = str(trade.get("id") or "")
            if not trade_id:
                raise ValueError("trade has no id")
            symbol = self._our_symbol(trade.get("symbol"))
            # An unreadable side is refused here, as a malformed trade, not later as a ledger halt.
            side = self._side(str(trade.get("side") or "")).upper()
            price = _positive(trade["price"])
            amount = _positive(trade["amount"])
            cost = float(trade.get("cost") or price * amount)
            fee = trade.get("fee") or {}
            filled_at = trade.get("datetime") or (_iso_from_ms(trade["timestamp"]) if trade.get("timestamp") else None)
            if not filled_at:
                raise ValueError("trade has no time")
            return ExchangeFill(
                exchange=self.adapter_name,
                trade_id=trade_id,
                order_id=str(trade.get("order") or "") or None,
                client_order_id=client_order_id,
                symbol=symbol,
                side=side,
                price=price,
                base_units=amount,
                quote_cost=cost,
                fee_amount=float(fee.get("cost") or 0.0),
                fee_currency=str(fee.get("currency") or symbol_currencies(symbol)[1]),
                filled_at=str(filled_at),
            )
        except (KeyError, TypeError, ValueError) as exc:
            error = AdapterError(f"{self.exchange_id} returned a malformed trade: {type(exc).__name__}", error_class=type(exc).__name__)
        raise error

    def _order_result(self, order: dict[str, Any], trades: list[dict[str, Any]], *, client_order_id: str | None) -> OrderResult:
        """An OrderResult from a ccxt order and the account's recent trades. The order's own trades must add up."""
        order_id = str(order.get("id") or "")
        if not order_id:
            raise AdapterError(f"{self.exchange_id} returned an order without an id")
        reported_client_id = order.get("clientOrderId")
        if client_order_id and reported_client_id and reported_client_id != client_order_id:
            raise AdapterError(f"{self.exchange_id} returned an order with another client order id")
        fills = [self._fill(trade, client_order_id) for trade in trades if str(trade.get("order") or "") == order_id]
        fill_units = sum(fill.base_units for fill in fills)
        filled = float(order.get("filled") or 0.0)
        if abs(fill_units - filled) > FILL_SUM_TOLERANCE * max(1.0, filled):
            raise AdapterFillsIncomplete(f"{self.exchange_id} order fills do not add up to its filled size yet")
        average = order.get("average")
        if not average and fill_units > 0:
            average = sum(fill.quote_cost for fill in fills) / fill_units
        return OrderResult(
            order_id=order_id,
            client_order_id=client_order_id or reported_client_id,
            status=self._status(order, filled),
            filled_base=filled,
            average_price=float(average) if average and filled > 0 else None,
            fills=fills,
        )

    @staticmethod
    def _since(order: dict[str, Any]) -> int | None:
        """The order's own time in ms: its trades cannot be older, so the trade read starts there."""
        timestamp = order.get("timestamp")
        try:
            return int(timestamp) if timestamp is not None else None
        except (TypeError, ValueError):
            return None

    def _order_summary(self, order: dict[str, Any]) -> dict[str, Any]:
        filled = float(order.get("filled") or 0.0)
        return {
            "order_id": str(order.get("id") or ""),
            "client_order_id": order.get("clientOrderId"),
            "symbol": self._our_symbol(order.get("symbol")),
            "side": str(order.get("side") or "").upper(),
            "type": order.get("type"),
            "status": self._status(order, filled),
            "amount": float(order.get("amount") or 0.0),
            "filled_base": filled,
            "average_price": float(order["average"]) if order.get("average") else None,
        }

    # -- ExchangeAdapter ------------------------------------------------------------------------------------

    async def fetch_ticker(self, symbol: str) -> Ticker:
        raw = await self._call("fetch_ticker", self.exchange.fetch_ticker, self._ccxt_symbol(symbol))
        try:
            return Ticker(
                bid=_positive(raw["bid"]),
                ask=_positive(raw["ask"]),
                last=_positive(raw["last"]),
                at=str(raw.get("datetime") or _iso_from_ms(raw["timestamp"])),
            )
        except (KeyError, TypeError, ValueError) as exc:
            error = AdapterError(f"{self.exchange_id} returned an incomplete ticker: {type(exc).__name__}", error_class=type(exc).__name__)
        raise error

    async def fetch_candles(self, symbol: str, timeframe: str, limit: int) -> list[Candle]:
        rows = await self._call("fetch_ohlcv", self.exchange.fetch_ohlcv, self._ccxt_symbol(symbol), timeframe, None, limit)
        try:
            return [
                Candle(
                    at=_iso_from_ms(row[0]),
                    open=float(row[1]),
                    high=float(row[2]),
                    low=float(row[3]),
                    close=float(row[4]),
                    volume=float(row[5]),
                )
                for row in rows
            ]
        except (IndexError, TypeError, ValueError) as exc:
            error = AdapterError(f"{self.exchange_id} returned a malformed candle: {type(exc).__name__}", error_class=type(exc).__name__)
        raise error

    async def fetch_balances(self) -> dict[str, float]:
        """Total balance per currency (free plus used), as the exchange reports it."""
        raw = await self._call("fetch_balance", self.exchange.fetch_balance)
        totals = raw.get("total") or {}
        return {str(currency): float(amount) for currency, amount in totals.items() if amount is not None}

    async def fetch_open_orders(self, symbol: str | None = None) -> list[dict]:
        market = self._ccxt_symbol(symbol) if symbol else None
        orders = await self._call("fetch_open_orders", self.exchange.fetch_open_orders, market)
        return [self._order_summary(order) for order in orders]

    async def create_market_order(
        self,
        symbol: str,
        side: str,
        *,
        size: float | None = None,
        quote_usd: float | None = None,
        base_units: float | None = None,
        client_order_id: str,
    ) -> OrderResult:
        """Send one market order sized in quote_usd (buys only) or base_units, then read back its state and fills.

        Before the order request: AdapterAuthError, AdapterUnavailable or AdapterError, and nothing was sent.
        From the order request on, any failure is AdapterUnknownOutcome: look the order up by client order id.
        An exchange auth or permission refusal from then on is AdapterAuthErrorAfterSend, which is both an
        AdapterUnknownOutcome and an AdapterAuthError.
        """
        ccxt_side = self._side(side)
        if not client_order_id:
            raise ValueError("client_order_id is required")
        if size is not None:
            # `size` is an alias for base_units the queue worker uses: amount in base currency.
            if quote_usd is not None or base_units is not None:
                raise ValueError("use size OR quote_usd/base_units, not both")
            base_units = size
        if (quote_usd is None) == (base_units is None):
            raise ValueError("give exactly one of size, quote_usd or base_units")
        if quote_usd is not None and ccxt_side != "buy":
            raise ValueError("quote_usd sizes buys only; size a sell in base_units")
        size = _positive(quote_usd if quote_usd is not None else base_units)
        market = self._ccxt_symbol(symbol)
        exchange = self.exchange

        await self._call("load_markets", exchange.load_markets)
        params: dict[str, Any] = {CLIENT_ORDER_ID_PARAMS[self.exchange_id]: client_order_id}
        if quote_usd is not None:
            params["cost"] = size  # ccxt sends a quote-sized market buy (Coinbase quote_size, Kraken viqc)

        # Post-send bound: the whole send-and-read-back block runs under one asyncio.timeout so the adapter
        # cannot outlive the member's 60 s live_limits lock. The bound is the configured LIVE_ORDER_TIMEOUT_SECONDS
        # clamped to the LIVE_ORDER_TIMEOUT_MAX_SECONDS cap settings load enforces (defence in depth: a value
        # written to env after startup is still clamped here). TimeoutError raised by asyncio.timeout is caught by
        # the broad except below and mapped to AdapterUnknownOutcome just like any other post-send failure --
        # never an outer wait_for, which would raise CancelledError and bypass the mapping.
        post_send_budget = min(float(env_number("LIVE_ORDER_TIMEOUT_SECONDS")), float(LIVE_ORDER_TIMEOUT_MAX_SECONDS))
        try:
            async with asyncio.timeout(post_send_budget):
                created = await exchange.create_order(market, "market", ccxt_side, size, None, params)
                order_id = str((created or {}).get("id") or "")
                if not order_id:
                    raise AdapterError("order response carries no order id")
                # The create responses carry no trades: read the order and its fills back.
                order = await exchange.fetch_order(order_id, market)
                trades = await exchange.fetch_my_trades(market, self._since(order))
                return self._order_result(order, trades, client_order_id=client_order_id)
        except Exception as exc:  # noqa: BLE001 - after the send, every failure leaves the outcome unknown
            name = type(exc).__name__
            logger.warning("%s market order %s outcome unknown after send: %s", self.exchange_id, client_order_id, name)
            # An auth refusal (PermissionDenied and AccountSuspended included) is still an unknown outcome, and also
            # an auth error so the caller can suspend the key.
            kind = AdapterAuthErrorAfterSend if isinstance(exc, ccxt_errors.AuthenticationError) else AdapterUnknownOutcome
            error = kind(f"{self.exchange_id} create_market_order outcome unknown after send: {name}", error_class=name)
        raise error

    async def fetch_order_by_client_id(self, client_order_id: str, symbol: str) -> OrderResult | None:
        """The order this member sent with client_order_id, or None only when the exchange proves there is none.

        Kraken filters on cl_ord_id server-side across open and closed orders, so a miss there is exhaustive and
        returns None. If Kraken lists any order under another client order id, the filter was not applied and
        nothing is proven: that raises AdapterUnavailable (inconclusive) instead. Coinbase Advanced (ccxt 4.5.95)
        has no lookup or filter by client order id: this scans one bounded page of the symbol's most recent orders,
        so a miss there proves nothing and raises AdapterUnavailable ("client_order_id lookup inconclusive"). A
        caller resolving an unknown outcome then keeps the order unknown and the member halted. The order's trades
        are read from its own timestamp on.
        """
        if not client_order_id:
            raise ValueError("client_order_id is required")
        market = self._ccxt_symbol(symbol)
        exchange = self.exchange
        if self.exchange_id == "kraken":
            params = {CLIENT_ORDER_ID_PARAMS["kraken"]: client_order_id}
            orders = await self._call("fetch_open_orders", exchange.fetch_open_orders, market, None, None, params)
            orders += await self._call("fetch_closed_orders", exchange.fetch_closed_orders, market, None, None, params)
            if any(order.get("clientOrderId") != client_order_id for order in orders):
                raise AdapterUnavailable(f"{self.exchange_id} {LOOKUP_INCONCLUSIVE_MESSAGE}")
        else:
            orders = await self._call("fetch_orders", exchange.fetch_orders, market)
        found = {str(order.get("id")): order for order in orders if order.get("clientOrderId") == client_order_id}
        if not found:
            if self.exchange_id == "kraken":
                return None
            raise AdapterUnavailable(f"{self.exchange_id} {LOOKUP_INCONCLUSIVE_MESSAGE}")
        if len(found) > 1:
            raise AdapterError(f"{self.exchange_id} lists several orders with one client order id")
        order = next(iter(found.values()))
        trades = await self._call("fetch_my_trades", exchange.fetch_my_trades, market, self._since(order))
        return self._order_result(order, trades, client_order_id=client_order_id)

    async def fetch_fills(self, order_id: str, symbol: str, *, client_order_id: str, since_ms: int | None = None) -> list[ExchangeFill]:
        """The order's trades among the account's trades in the symbol since since_ms (default: the order's own time),
        under the same trade ids as create_market_order reports, so a fill seen both ways books once.

        Every fill carries client_order_id, so an order already booked under a synthetic client_order: id refuses
        them. The list may still fall short of the order's filled size: a caller booking it checks the total first.
        """
        if not client_order_id:
            raise ValueError("client_order_id is required")
        market = self._ccxt_symbol(symbol)
        exchange = self.exchange
        if since_ms is None:
            order = await self._call("fetch_order", exchange.fetch_order, order_id, market)
            since_ms = self._since(order or {})
        trades = await self._call("fetch_my_trades", exchange.fetch_my_trades, market, since_ms)
        return [self._fill(trade, client_order_id) for trade in trades if str(trade.get("order") or "") == str(order_id)]

    async def cancel_order(self, order_id: str, symbol: str) -> None:
        await self._call("cancel_order", self.exchange.cancel_order, order_id, self._ccxt_symbol(symbol))

    async def close(self) -> None:
        """Close the ccxt session and drop the exchange object, and with it the key. Safe to call twice."""
        exchange, self._exchange = self._exchange, None
        if exchange is not None:
            await self._call("close", exchange.close)
