from dataclasses import asdict, dataclass
from typing import Any, Literal

from services.ledger_service_v2 import LIVE_BOOK, LedgerServiceV2

UNITS_TOLERANCE = 1e-12
# Trade ids the live service makes up for an order whose exchange reports no per-trade id
# (LiveTradingServiceV2.exchange_fill_from_order). Each one books the order's whole cumulative fill.
SYNTHETIC_TRADE_ID_PREFIXES = ("order:", "client_order:")


class LiveLedgerError(RuntimeError):
    """A live fill cannot be booked exactly. The caller halts live trading for the member."""


@dataclass(frozen=True)
class ExchangeFill:
    """One exchange trade. fee_amount is the fee as the exchange reports it, in fee_currency (not converted to USD)."""

    exchange: str
    trade_id: str
    order_id: str | None
    client_order_id: str | None
    symbol: str
    side: Literal["BUY", "SELL"]
    price: float
    base_units: float
    quote_cost: float
    fee_amount: float
    fee_currency: str
    filled_at: str


def is_synthetic_trade_id(trade_id: str | None) -> bool:
    return str(trade_id or "").startswith(SYNTHETIC_TRADE_ID_PREFIXES)


def symbol_currencies(symbol: str) -> tuple[str, str]:
    base, _, quote = symbol.replace("/", "-").partition("-")
    return base.upper(), quote.upper()


class LiveFillRecorderV2:
    """Writes exchange fills into the member's live ledger book. Paper balances are never touched.

    Rule for every live booking path: hold the member's live_limits:{user_id} lock (LiveLimitsServiceV2.acquire_lock)
    around finalizing the order and calling record(), and never book without it. The live limits read usage under
    that lock, so a fill booked outside it can slip past a limit check.
    """

    def __init__(self, db):
        self.db = db
        self.ledger = LedgerServiceV2(db)

    @staticmethod
    def _position_from(entries: list[dict[str, Any]]) -> dict[str, float]:
        units = sum(float(entry.get("base_delta", 0.0) or 0.0) for entry in entries)
        cost_basis = sum(float(entry.get("cost_basis_delta", 0.0) or 0.0) for entry in entries)
        units = round(units, 12)
        cost_basis = round(max(0.0, cost_basis), 8) if units > UNITS_TOLERANCE else 0.0
        avg_cost = round(cost_basis / units, 8) if units > UNITS_TOLERANCE else 0.0
        return {"base_units": units, "cost_basis": cost_basis, "avg_cost": avg_cost}

    async def live_position(self, user_id: str, symbol: str) -> dict[str, float]:
        """Units, cost basis and average cost of one symbol in the live book."""
        return self._position_from(await self.ledger.symbol_entries(user_id, symbol, LIVE_BOOK))

    @staticmethod
    def fee_in_usd(fill: ExchangeFill) -> float:
        base, quote = symbol_currencies(fill.symbol)
        currency = fill.fee_currency.upper()
        if currency == quote:
            return float(fill.fee_amount)
        if currency == base:
            return float(fill.fee_amount) * float(fill.price)
        raise LiveLedgerError(f"fee currency {fill.fee_currency} of trade {fill.trade_id} cannot be converted to USD")

    @staticmethod
    def fee_in_base_units(fill: ExchangeFill) -> float:
        """Coins the exchange kept as the fee: a base-currency fee shrinks what a buy adds and grows what a sell removes."""
        base, _ = symbol_currencies(fill.symbol)
        return float(fill.fee_amount) if fill.fee_currency.upper() == base else 0.0

    @staticmethod
    def _validate(fill: ExchangeFill) -> None:
        _, quote = symbol_currencies(fill.symbol)
        if quote != "USD":
            raise LiveLedgerError(f"live ledger books USD-quoted symbols only, got {fill.symbol}")
        if fill.side not in ("BUY", "SELL"):
            raise LiveLedgerError(f"unknown fill side {fill.side!r}")
        if not fill.trade_id or not fill.exchange:
            raise LiveLedgerError("a live fill needs its exchange and trade id")
        if not (fill.base_units > 0 and fill.price > 0 and fill.quote_cost > 0):
            raise LiveLedgerError(f"trade {fill.trade_id} has a non-positive size, price or cost")
        if fill.fee_amount < 0:
            raise LiveLedgerError(f"trade {fill.trade_id} has a negative fee")

    async def _check_one_trade_id_source(self, user_id: str, fill: ExchangeFill) -> None:
        """Refuse a second trade-id source for one order.

        A synthetic trade id books the order's whole cumulative fill; real trade ids book it trade by trade. The
        unique index keys on the trade id, so an order booked once each way would count its fill twice. An order
        (same member and exchange, same exchange or client order id) already booked under a synthetic id takes no
        other id, and one booked under real ids takes no synthetic id. Several real trades of one order are fine.
        """
        same_order = []
        if fill.order_id:
            same_order.append({"order_id": fill.order_id})
        if fill.client_order_id:
            same_order.append({"client_order_id": fill.client_order_id})
        if not same_order:
            return
        query = {"user_id": user_id, "book": LIVE_BOOK, "exchange": fill.exchange, "$or": same_order}
        booked = await self.db.ledger_entries.find(query, {"_id": 0, "trade_id": 1}).to_list(None)
        for entry in booked:
            other = entry.get("trade_id")
            if other != fill.trade_id and (is_synthetic_trade_id(other) or is_synthetic_trade_id(fill.trade_id)):
                raise LiveLedgerError(f"order of trade {fill.trade_id} is already booked under trade {other}; one trade-id source per order")

    async def record(self, user_id: str, fill: ExchangeFill, live_order_id: str | None) -> list[dict[str, Any]] | None:
        """Write one exchange trade into the live book.

        Returns the entries this call wrote, or None when every entry of the trade was already there.
        A retry after a crash between inserts writes only the missing entries.
        Raises LiveLedgerError when the trade's order is already booked under another trade-id source.
        """
        self._validate(fill)
        await self._check_one_trade_id_source(user_id, fill)
        fee = round(self.fee_in_usd(fill), 8)
        fee_units = self.fee_in_base_units(fill)
        order = {
            "order_id": fill.order_id,
            "client_order_id": fill.client_order_id,
            "live_order_id": live_order_id,
            "fill": asdict(fill),
        }
        book = {"book": LIVE_BOOK, "exchange": fill.exchange, "trade_id": fill.trade_id, "skip_existing": True}

        if fill.side == "BUY":
            units_received = round(fill.base_units - fee_units, 12)
            if units_received <= UNITS_TOLERANCE:
                raise LiveLedgerError(f"base-currency fee of trade {fill.trade_id} is not smaller than its size")
            written = await self.ledger.record_buy_fill(
                user_id, fill.symbol, fill.price, units_received, notional_usd=fill.quote_cost, fee_usd=fee, order=order, **book
            )
        else:
            # The position before this trade: on a retry, entries this trade already wrote must not count.
            entries = await self.ledger.symbol_entries(user_id, fill.symbol, LIVE_BOOK)
            prior = [entry for entry in entries if (entry.get("exchange"), entry.get("trade_id")) != (fill.exchange, fill.trade_id)]
            position = self._position_from(prior)
            units_removed = round(fill.base_units + fee_units, 12)
            if position["base_units"] <= UNITS_TOLERANCE or units_removed > position["base_units"] + UNITS_TOLERANCE:
                raise LiveLedgerError("sell exceeds live position")
            sold_cost_basis = round(position["cost_basis"] * units_removed / position["base_units"], 8)
            gross = float(fill.quote_cost)
            # A quote-currency fee comes out of the proceeds. A base-currency fee was paid in coins, whose cost
            # basis is already in sold_cost_basis, so subtracting it again would count it twice.
            net = gross - fee if fee_units == 0 else gross
            written = await self.ledger.record_sell_fill(
                user_id,
                fill.symbol,
                fill.price,
                units_removed,
                gross_proceeds=gross,
                net_proceeds=net,
                fee_usd=fee,
                sold_cost_basis=sold_cost_basis,
                realized_pnl=round(net - sold_cost_basis, 8),
                order=order,
                **book,
            )
        return written or None
