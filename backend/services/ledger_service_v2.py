import hashlib
from datetime import UTC, datetime
from typing import Any

from pymongo.errors import DuplicateKeyError

# A ledger book keeps one set of balances apart from another: paper fills and live exchange fills
# never mix. Entries written before books existed have no book field and belong to paper.
PAPER_BOOK = "paper"
LIVE_BOOK = "live"
BOOKS = (PAPER_BOOK, LIVE_BOOK)


def book_filter(book: str) -> Any:
    """The ledger_entries filter value for one book."""
    if book == PAPER_BOOK:
        return {"$in": [None, PAPER_BOOK]}
    if book == LIVE_BOOK:
        return LIVE_BOOK
    raise ValueError(f"ledger book must be one of {BOOKS}")


class LedgerServiceV2:
    """Append-only ledger and reconciliation helper.

    The ledger is the audit source for cash, fees, fills, and realized PnL.
    Existing portfolio state/positions remain fast read models that can be
    reconciled against ledger-derived balances.
    """

    def __init__(self, db):
        self.db = db

    @staticmethod
    def utc_now() -> str:
        return datetime.now(UTC).isoformat()

    @staticmethod
    def stable_entry_id(entry: dict[str, Any]) -> str:
        keys = [
            "user_id",
            "event_type",
            "symbol",
            "side",
            "client_order_id",
            "order_id",
            "amount_usd",
            "base_units",
            "sequence",
        ]
        if entry.get("book") not in (None, PAPER_BOOK):
            # Paper ids stay byte-identical to the ids written before books existed.
            keys += ["book", "exchange", "trade_id"]
        material = "|".join(str(entry.get(key, "")) for key in keys)
        return hashlib.sha256(material.encode("utf-8")).hexdigest()

    async def append_entry(self, entry: dict[str, Any], skip_existing: bool = False) -> dict[str, Any] | None:
        """Insert one entry. With skip_existing, an entry already in the ledger returns None instead of raising."""
        now = self.utc_now()
        book = entry.get("book") or PAPER_BOOK
        book_filter(book)
        normalized = {
            "book": book,
            "user_id": entry["user_id"],
            "event_type": entry["event_type"],
            "symbol": entry.get("symbol"),
            "side": entry.get("side"),
            "amount_usd": round(float(entry.get("amount_usd", 0.0) or 0.0), 8),
            "base_units": round(float(entry.get("base_units", 0.0) or 0.0), 12),
            "price": round(float(entry.get("price", 0.0) or 0.0), 8),
            "fee_usd": round(float(entry.get("fee_usd", 0.0) or 0.0), 8),
            "realized_pnl": round(float(entry.get("realized_pnl", 0.0) or 0.0), 8),
            "cash_delta": round(float(entry.get("cash_delta", 0.0) or 0.0), 8),
            "base_delta": round(float(entry.get("base_delta", 0.0) or 0.0), 12),
            "cost_basis_delta": round(float(entry.get("cost_basis_delta", 0.0) or 0.0), 8),
            "order_id": entry.get("order_id"),
            "client_order_id": entry.get("client_order_id"),
            "idempotency_key": entry.get("idempotency_key"),
            "source": entry.get("source", "portfolio_service_v2"),
            "metadata": entry.get("metadata", {}),
            "sequence": int(entry.get("sequence", 0)),
            "created_at": entry.get("created_at") or now,
        }
        if book != PAPER_BOOK:
            # Exchange trade identity: the uniq_live_fill_trade index keys on it.
            normalized["exchange"] = entry.get("exchange")
            normalized["trade_id"] = entry.get("trade_id")
        normalized["entry_id"] = entry.get("entry_id") or self.stable_entry_id(normalized)
        try:
            await self.db.ledger_entries.insert_one(dict(normalized))  # copy: insert_one adds an ObjectId _id that breaks JSON responses
        except DuplicateKeyError:
            if not skip_existing:
                raise
            return None
        return normalized

    @staticmethod
    def _book_fields(book: str, exchange: str | None, trade_id: str | None) -> dict[str, Any]:
        if book == PAPER_BOOK:
            return {"book": PAPER_BOOK}
        return {"book": book, "exchange": exchange, "trade_id": trade_id}

    async def record_buy_fill(
        self,
        user_id: str,
        symbol: str,
        filled_price: float,
        base_units: float,
        notional_usd: float,
        fee_usd: float = 0.0,
        order: dict[str, Any] | None = None,
        book: str = PAPER_BOOK,
        exchange: str | None = None,
        trade_id: str | None = None,
        skip_existing: bool = False,
    ) -> list[dict[str, Any]]:
        """Write the BUY_FILL and FEE entries. With skip_existing, entries already present are left out of the result."""
        order = order or {}
        gross_notional = float(notional_usd)
        fee = float(fee_usd or 0.0)
        cost_basis = gross_notional
        common = {
            **self._book_fields(book, exchange, trade_id),
            "user_id": user_id,
            "symbol": symbol,
            "side": "BUY",
            "price": filled_price,
            "order_id": order.get("order_id"),
            "client_order_id": order.get("client_order_id"),
            "idempotency_key": order.get("idempotency_key"),
            "metadata": {"order": order},
        }
        entries = [
            await self.append_entry(
                {
                    **common,
                    "event_type": "BUY_FILL",
                    "amount_usd": gross_notional,
                    "base_units": base_units,
                    "cash_delta": -cost_basis,
                    "base_delta": base_units,
                    "cost_basis_delta": cost_basis,
                    "fee_usd": fee,
                    "sequence": 1,
                },
                skip_existing=skip_existing,
            ),
            await self.append_entry(
                {
                    **common,
                    "event_type": "FEE",
                    "amount_usd": fee,
                    "cash_delta": 0.0,
                    "fee_usd": fee,
                    "sequence": 2,
                },
                skip_existing=skip_existing,
            ),
        ]
        return [entry for entry in entries if entry is not None]

    async def record_sell_fill(
        self,
        user_id: str,
        symbol: str,
        filled_price: float,
        base_units: float,
        gross_proceeds: float,
        net_proceeds: float,
        fee_usd: float = 0.0,
        sold_cost_basis: float = 0.0,
        realized_pnl: float = 0.0,
        order: dict[str, Any] | None = None,
        book: str = PAPER_BOOK,
        exchange: str | None = None,
        trade_id: str | None = None,
        skip_existing: bool = False,
    ) -> list[dict[str, Any]]:
        """Write the SELL_FILL, REALIZED_PNL and FEE entries. With skip_existing, entries already present are left out."""
        order = order or {}
        common = {
            **self._book_fields(book, exchange, trade_id),
            "user_id": user_id,
            "symbol": symbol,
            "side": "SELL",
            "price": filled_price,
            "order_id": order.get("order_id"),
            "client_order_id": order.get("client_order_id"),
            "idempotency_key": order.get("idempotency_key"),
            "metadata": {"order": order},
        }
        entries = [
            await self.append_entry(
                {
                    **common,
                    "event_type": "SELL_FILL",
                    "amount_usd": gross_proceeds,
                    "base_units": base_units,
                    "cash_delta": net_proceeds,
                    "base_delta": -float(base_units),
                    "cost_basis_delta": -float(sold_cost_basis),
                    "fee_usd": fee_usd,
                    "realized_pnl": realized_pnl,
                    "sequence": 1,
                },
                skip_existing=skip_existing,
            ),
            await self.append_entry(
                {
                    **common,
                    "event_type": "REALIZED_PNL",
                    "amount_usd": realized_pnl,
                    "realized_pnl": realized_pnl,
                    "sequence": 2,
                },
                skip_existing=skip_existing,
            ),
            await self.append_entry(
                {
                    **common,
                    "event_type": "FEE",
                    "amount_usd": fee_usd,
                    "fee_usd": fee_usd,
                    "sequence": 3,
                },
                skip_existing=skip_existing,
            ),
        ]
        return [entry for entry in entries if entry is not None]

    async def list_entries(self, user_id: str, limit: int = 250, book: str = PAPER_BOOK) -> list[dict[str, Any]]:
        query = {"user_id": user_id, "book": book_filter(book)}
        return await self.db.ledger_entries.find(query, {"_id": 0}).sort("created_at", -1).limit(limit).to_list(limit)

    async def book_entries(self, user_id: str, book: str) -> list[dict[str, Any]]:
        """Every entry of one book, oldest first, with no limit (the live limits need the whole live book)."""
        query = {"user_id": user_id, "book": book_filter(book)}
        return await self.db.ledger_entries.find(query, {"_id": 0}).sort("created_at", 1).to_list(None)

    async def symbol_entries(self, user_id: str, symbol: str, book: str) -> list[dict[str, Any]]:
        """Every entry of one symbol in one book, oldest first."""
        query = {"user_id": user_id, "book": book_filter(book), "symbol": symbol}
        return await self.db.ledger_entries.find(query, {"_id": 0}).sort("created_at", 1).to_list(None)

    async def live_book_units(self, user_ids: list[str] | None = None) -> dict[tuple[str, str | None, str], float]:
        """Live book units per (member, exchange the fill was booked under, symbol), for every member or only these.

        Reads the live book only. Units are summed and rounded as live_position rounds them; zero positions stay in.
        """
        query: dict[str, Any] = {"book": book_filter(LIVE_BOOK)}
        if user_ids is not None:
            query["user_id"] = {"$in": list(user_ids)}
        projection = {"_id": 0, "user_id": 1, "exchange": 1, "symbol": 1, "base_delta": 1}
        units: dict[tuple[str, str | None, str], float] = {}
        async for entry in self.db.ledger_entries.find(query, projection):
            symbol = entry.get("symbol")
            if not symbol or not entry.get("user_id"):
                continue
            key = (str(entry["user_id"]), entry.get("exchange"), str(symbol))
            units[key] = units.get(key, 0.0) + float(entry.get("base_delta", 0.0) or 0.0)
        return {key: round(value, 12) for key, value in units.items()}

    async def order_trade_ids(
        self, user_id: str, exchange: str, *, order_id: str | None, client_order_id: str | None, book: str = LIVE_BOOK
    ) -> list[str]:
        """Trade ids booked in one book for one order of one exchange, matched on its exchange or client order id."""
        same_order = [{key: value} for key, value in (("order_id", order_id), ("client_order_id", client_order_id)) if value]
        if not same_order:
            return []
        query = {"user_id": user_id, "book": book_filter(book), "exchange": exchange, "$or": same_order}
        entries = await self.db.ledger_entries.find(query, {"_id": 0, "trade_id": 1}).to_list(None)
        return [str(entry["trade_id"]) for entry in entries if entry.get("trade_id")]

    async def rebuild_from_ledger(self, user_id: str, starting_cash: float = 10000.0, book: str = PAPER_BOOK) -> dict[str, Any]:
        """Balances from one book. For the live book pass starting_cash 0: its cash is the net cash flow of live fills."""
        query = {"user_id": user_id, "book": book_filter(book)}
        entries = await self.db.ledger_entries.find(query, {"_id": 0}).sort("created_at", 1).to_list(10000)
        cash_balance = float(starting_cash)
        realized_pnl = 0.0
        positions: dict[str, dict[str, float]] = {}

        for entry in entries:
            symbol = entry.get("symbol")
            event_type = entry.get("event_type")
            cash_balance += float(entry.get("cash_delta", 0.0) or 0.0)
            # SELL_FILL entries carry realized_pnl for display; the REALIZED_PNL entry is the
            # single accounting source, so counting both would double realized PnL.
            if event_type == "REALIZED_PNL":
                realized_pnl += float(entry.get("realized_pnl", 0.0) or 0.0)
            if symbol:
                position = positions.setdefault(symbol, {"base_units": 0.0, "notional_usd": 0.0, "fees_paid_usd": 0.0})
                position["base_units"] += float(entry.get("base_delta", 0.0) or 0.0)
                position["notional_usd"] += float(entry.get("cost_basis_delta", 0.0) or 0.0)
                if event_type == "FEE":
                    position["fees_paid_usd"] += float(entry.get("fee_usd", 0.0) or 0.0)

        normalized_positions = []
        for symbol, position in positions.items():
            units = round(position["base_units"], 12)
            notional = max(0.0, round(position["notional_usd"], 8))
            if abs(units) <= 1e-12:
                continue
            normalized_positions.append(
                {
                    "symbol": symbol,
                    "base_units": units,
                    "notional_usd": notional,
                    "avg_price": round(notional / units, 8) if units else 0.0,
                    "fees_paid_usd": round(position["fees_paid_usd"], 8),
                }
            )

        return {
            "user_id": user_id,
            "book": book,
            "cash_balance": round(cash_balance, 8),
            "realized_pnl": round(realized_pnl, 8),
            "positions": normalized_positions,
            "ledger_entries": len(entries),
            "rebuilt_at": self.utc_now(),
        }

    async def reconcile(self, user_id: str, starting_cash: float = 10000.0, tolerance: float = 1e-6, book: str = PAPER_BOOK) -> dict[str, Any]:
        rebuilt = await self.rebuild_from_ledger(user_id, starting_cash=starting_cash, book=book)
        state = await self.db.portfolio_state.find_one({"user_id": user_id}, {"_id": 0}) or {}
        current_positions = await self.db.positions_v2.find({"user_id": user_id}, {"_id": 0}).to_list(1000)

        issues = []
        current_cash = round(float(state.get("cash_balance", starting_cash)), 8)
        if abs(current_cash - rebuilt["cash_balance"]) > tolerance:
            issues.append(
                {
                    "type": "cash_mismatch",
                    "current": current_cash,
                    "rebuilt": rebuilt["cash_balance"],
                    "delta": round(current_cash - rebuilt["cash_balance"], 8),
                }
            )

        current_by_symbol = {p["symbol"]: p for p in current_positions}
        rebuilt_by_symbol = {p["symbol"]: p for p in rebuilt["positions"]}
        for symbol in sorted(set(current_by_symbol) | set(rebuilt_by_symbol)):
            current = current_by_symbol.get(symbol, {})
            rebuilt_position = rebuilt_by_symbol.get(symbol, {})
            for key in ["base_units", "notional_usd"]:
                current_value = round(float(current.get(key, 0.0) or 0.0), 12 if key == "base_units" else 8)
                rebuilt_value = round(float(rebuilt_position.get(key, 0.0) or 0.0), 12 if key == "base_units" else 8)
                if abs(current_value - rebuilt_value) > tolerance:
                    issues.append(
                        {
                            "type": "position_mismatch",
                            "symbol": symbol,
                            "field": key,
                            "current": current_value,
                            "rebuilt": rebuilt_value,
                            "delta": round(current_value - rebuilt_value, 12 if key == "base_units" else 8),
                        }
                    )

        report = {
            "user_id": user_id,
            "book": book,
            "status": "ok" if not issues else "mismatch",
            "issues": issues,
            "rebuilt": rebuilt,
            "checked_at": self.utc_now(),
        }
        await self.db.reconciliation_reports.insert_one(report.copy())
        return report
