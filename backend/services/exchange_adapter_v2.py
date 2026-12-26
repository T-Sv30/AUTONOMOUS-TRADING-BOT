"""The exchange adapter interface (M3): one protocol for the paper simulator and for real exchanges through ccxt.

Adapters never place an order on their own: the caller owns the gate, the approval, the limits and the halts.
Errors an adapter raises carry the operation and the exception class only, never exchange text or credentials.
"""

from dataclasses import dataclass, field
from typing import Literal, Protocol, runtime_checkable

# One ExchangeFill type for the whole live path: the adapters produce it and LiveFillRecorderV2 books it.
from services.live_fill_recorder_v2 import ExchangeFill

__all__ = [
    "ORDER_STATUSES",
    "AdapterAuthError",
    "AdapterAuthErrorAfterSend",
    "AdapterError",
    "AdapterFillsIncomplete",
    "AdapterUnavailable",
    "AdapterUnknownOutcome",
    "Candle",
    "ExchangeAdapter",
    "ExchangeFill",
    "OrderResult",
    "OrderStatus",
    "Ticker",
]

OrderStatus = Literal["open", "filled", "partially_filled", "canceled", "rejected"]
ORDER_STATUSES: tuple[str, ...] = ("open", "filled", "partially_filled", "canceled", "rejected")


@dataclass(frozen=True)
class Ticker:
    bid: float
    ask: float
    last: float
    at: str  # ISO-8601 UTC time of the quote


@dataclass(frozen=True)
class Candle:
    at: str  # ISO-8601 UTC open time of the candle
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class OrderResult:
    """An order as the exchange reports it.

    status: open (nothing filled yet), partially_filled (some filled, the order may still fill), filled,
    canceled (final; filled_base may be above 0 when part filled before the cancel) or rejected.
    average_price is None while nothing is filled. fills are the exchange trades of this order that the
    adapter could see; for a ccxt order they add up to filled_base.
    """

    order_id: str
    client_order_id: str | None
    status: OrderStatus
    filled_base: float
    average_price: float | None
    fills: list[ExchangeFill] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.status not in ORDER_STATUSES:
            raise ValueError(f"order status must be one of {ORDER_STATUSES}, got {self.status!r}")


class AdapterError(RuntimeError):
    """An adapter call failed. The message names the operation and the exception class, never exchange text."""

    def __init__(self, message: str, *, error_class: str | None = None):
        super().__init__(message)
        self.error_class = error_class


class AdapterAuthError(AdapterError):
    """The exchange refused the key: revoked, expired, or missing a permission."""


class AdapterUnavailable(AdapterError):
    """The exchange could not be reached or answered: timeout, 5xx, maintenance or rate limit. Nothing was sent."""


class AdapterFillsIncomplete(AdapterError):
    """The trades the exchange listed for an order do not add up to its filled size (a missed page, or a lag).

    Nothing may be booked from them: a caller resolving the order leaves it unresolved and retries later.
    """


class AdapterUnknownOutcome(AdapterError):
    """An order request was sent and its result is unknown. Never retry it blind: look it up by client order id."""


class AdapterAuthErrorAfterSend(AdapterUnknownOutcome, AdapterAuthError):
    """The exchange refused the key after the order request was sent (for example a key revoked mid-day).

    It is first an unknown outcome: halt and resolve by client order id, never re-submit. It is also an auth error,
    so a caller that catches AdapterAuthError can suspend the key (CredentialHealthV2.on_order_auth_error).
    """


@runtime_checkable
class ExchangeAdapter(Protocol):
    async def fetch_ticker(self, symbol: str) -> Ticker: ...

    async def fetch_candles(self, symbol: str, timeframe: str, limit: int) -> list[Candle]: ...

    async def fetch_balances(self) -> dict[str, float]: ...

    async def fetch_open_orders(self, symbol: str | None = None) -> list[dict]: ...

    async def create_market_order(
        self,
        symbol: str,
        side: str,
        *,
        quote_usd: float | None = None,
        base_units: float | None = None,
        client_order_id: str,
    ) -> OrderResult: ...

    async def fetch_order_by_client_id(self, client_order_id: str, symbol: str) -> OrderResult | None: ...

    async def fetch_fills(self, order_id: str, symbol: str, *, client_order_id: str, since_ms: int | None = None) -> list[ExchangeFill]:
        """The order's trades, each stamped with client_order_id so the recorder's one-trade-id-source guard sees them.

        since_ms bounds the trade read (default: the order's own timestamp). A caller booking them checks their
        base total against the order's filled size first.
        """
        ...

    async def cancel_order(self, order_id: str, symbol: str) -> None: ...

    async def close(self) -> None: ...
