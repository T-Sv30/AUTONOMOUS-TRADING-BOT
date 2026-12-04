import os

os.environ.setdefault("DEBUG", "True")
os.environ.setdefault("JWT_SECRET", "test-secret-for-route-model-import")

import re
from pathlib import Path

import pytest
from fakes import FakeCollection, FakeDB

from api_routes_v2 import BotConfigUpdate
from services.ledger_service_v2 import LedgerServiceV2
from services.portfolio_service_v2 import PortfolioServiceV2

BACKEND = Path(__file__).resolve().parents[1]


@pytest.mark.asyncio
async def test_ledger_records_buy_fill_and_rebuilds_state():
    db = FakeDB()
    ledger = LedgerServiceV2(db)

    await ledger.record_buy_fill(
        "user-1",
        "BTC-USD",
        filled_price=100.0,
        base_units=1.0,
        notional_usd=100.0,
        fee_usd=0.1,
        order={"order_id": "order-1", "client_order_id": "client-1"},
    )
    rebuilt = await ledger.rebuild_from_ledger("user-1", starting_cash=1000.0)

    assert rebuilt["cash_balance"] == 900.0
    assert rebuilt["ledger_entries"] == 2
    assert rebuilt["positions"] == [
        {
            "symbol": "BTC-USD",
            "base_units": 1.0,
            "notional_usd": 100.0,
            "avg_price": 100.0,
            "fees_paid_usd": 0.1,
        }
    ]


@pytest.mark.asyncio
async def test_ledger_records_sell_fill_and_realized_pnl():
    db = FakeDB()
    ledger = LedgerServiceV2(db)

    await ledger.record_buy_fill("user-1", "BTC-USD", 100.0, 1.0, 100.0, 0.0)
    await ledger.record_sell_fill(
        "user-1",
        "BTC-USD",
        filled_price=120.0,
        base_units=1.0,
        gross_proceeds=120.0,
        net_proceeds=119.9,
        fee_usd=0.1,
        sold_cost_basis=100.0,
        realized_pnl=19.9,
    )
    rebuilt = await ledger.rebuild_from_ledger("user-1", starting_cash=1000.0)

    assert rebuilt["cash_balance"] == 1019.9
    assert rebuilt["realized_pnl"] == 19.9
    assert rebuilt["positions"] == []


@pytest.mark.asyncio
async def test_reconciliation_reports_ok_when_state_matches_ledger():
    db = FakeDB()
    portfolio = PortfolioServiceV2(db)

    await portfolio.ensure_account_state("user-1", starting_cash=1000.0)
    await portfolio.record_buy_fill(
        "user-1",
        "ETH-USD",
        filled_price=50.0,
        base_units=2.0,
        notional_usd=100.0,
        fee_usd=0.0,
        order={"order_id": "buy-1", "client_order_id": "client-buy-1"},
    )
    report = await portfolio.reconcile_with_ledger("user-1", starting_cash=1000.0)

    assert report["status"] == "ok"
    assert report["issues"] == []
    assert len(db.reconciliation_reports.docs) == 1


@pytest.mark.asyncio
async def test_reconciliation_reports_ok_with_nonzero_buy_fee():
    db = FakeDB()
    portfolio = PortfolioServiceV2(db)

    await portfolio.ensure_account_state("user-1", starting_cash=1000.0)
    await portfolio.record_buy_fill(
        "user-1",
        "BTC-USD",
        filled_price=100.0,
        base_units=1.0,
        notional_usd=100.0,
        fee_usd=0.1,
        order={"order_id": "buy-fee-1", "client_order_id": "client-buy-fee-1"},
    )

    state = await db.portfolio_state.find_one({"user_id": "user-1"}, {"_id": 0})
    position = await db.positions_v2.find_one({"user_id": "user-1", "symbol": "BTC-USD"}, {"_id": 0})
    report = await portfolio.reconcile_with_ledger("user-1", starting_cash=1000.0)

    assert state["cash_balance"] == 900.0
    assert position["notional_usd"] == 100.0
    assert position["fees_paid_usd"] == 0.1
    assert report["status"] == "ok"
    assert report["issues"] == []


@pytest.mark.asyncio
async def test_reconciliation_detects_cash_and_position_mismatches():
    db = FakeDB()
    portfolio = PortfolioServiceV2(db)

    await portfolio.ensure_account_state("user-1", starting_cash=1000.0)
    await portfolio.record_buy_fill("user-1", "BTC-USD", 100.0, 1.0, 100.0, 0.0)
    await db.portfolio_state.update_one({"user_id": "user-1"}, {"$inc": {"cash_balance": 10.0}}, upsert=True)
    await db.positions_v2.update_one({"user_id": "user-1", "symbol": "BTC-USD"}, {"$set": {"base_units": 1.5}}, upsert=True)

    report = await portfolio.reconcile_with_ledger("user-1", starting_cash=1000.0)

    assert report["status"] == "mismatch"
    issue_types = {issue["type"] for issue in report["issues"]}
    assert "cash_mismatch" in issue_types
    assert "position_mismatch" in issue_types


@pytest.mark.asyncio
async def test_portfolio_records_ledger_entries_for_buy_and_sell_fills():
    db = FakeDB()
    portfolio = PortfolioServiceV2(db)

    await portfolio.ensure_account_state("user-1", starting_cash=1000.0)
    await portfolio.record_buy_fill("user-1", "BTC-USD", 100.0, 1.0, 100.0, 0.0, order={"order_id": "b1"})
    result = await portfolio.record_sell_fill("user-1", "BTC-USD", 120.0, 1.0, 0.0, order={"order_id": "s1"})
    entries = await LedgerServiceV2(db).list_entries("user-1", limit=20)

    assert result["realized_pnl"] == 20.0
    event_types = {entry["event_type"] for entry in entries}
    assert "BUY_FILL" in event_types
    assert "SELL_FILL" in event_types
    assert "REALIZED_PNL" in event_types
    assert len(entries) == 5


def test_bot_config_update_payload_does_not_require_client_user_id():
    # The route sets user_id from the token; client user_id and is_active keys are ignored (M1.5b task 12).
    config = BotConfigUpdate(user_id="someone-else", is_active=True, symbols=["BTC-USD"])

    assert config.model_dump(exclude_unset=True) == {"symbols": ["BTC-USD"]}


class BookCheckingCollection(FakeCollection):
    """ledger_entries stand-in that fails any read whose filter does not name a book."""

    def __init__(self):
        super().__init__()
        self.reads: list[dict] = []

    def _check(self, query):
        assert "book" in (query or {}), f"ledger_entries read without a book filter: {query}"
        self.reads.append(query)

    def find(self, query=None, projection=None):
        self._check(query)
        return super().find(query, projection)

    async def find_one(self, query=None, projection=None, sort=None):
        self._check(query)
        return await super().find_one(query, projection, sort)

    async def count_documents(self, query=None):
        self._check(query)
        return await super().count_documents(query)

    def aggregate(self, pipeline):
        match = next((stage["$match"] for stage in pipeline if "$match" in stage), None)
        self._check(match)
        raise NotImplementedError("aggregate is not used by the ledger readers")


@pytest.mark.asyncio
async def test_every_ledger_query_names_a_book():
    db = FakeDB()
    db.ledger_entries = BookCheckingCollection()
    portfolio = PortfolioServiceV2(db)
    ledger = LedgerServiceV2(db)

    await portfolio.ensure_account_state("user-1", starting_cash=1000.0)
    await portfolio.record_buy_fill("user-1", "BTC-USD", 100.0, 1.0, 100.0, 0.1, order={"order_id": "b1"})

    await ledger.rebuild_from_ledger("user-1", starting_cash=1000.0)
    await ledger.reconcile("user-1", starting_cash=1000.0)
    await ledger.list_entries("user-1")
    await ledger.book_entries("user-1", "live")
    await ledger.order_trade_ids("user-1", "kraken", order_id="o-1", client_order_id="c-1")
    await portfolio.rebuild_from_ledger("user-1", starting_cash=1000.0)
    await portfolio.reconcile_with_ledger("user-1", starting_cash=1000.0)
    await portfolio.get_dashboard_stats("user-1")

    assert db.ledger_entries.reads, "the readers above must query ledger_entries"


def test_only_the_ledger_service_reads_ledger_entries():
    # Every reader lives in LedgerServiceV2, so test_every_ledger_query_names_a_book covers them all.
    # A new direct reader elsewhere must be added there (or route through the ledger service).
    allowed = {"services/ledger_service_v2.py", "services/mongo_indexes_v2.py"}
    pattern = re.compile(r"\.ledger_entries\b|\[[\"']ledger_entries[\"']\]")
    touching = {
        path.relative_to(BACKEND).as_posix()
        for path in BACKEND.rglob("*.py")
        if "tests" not in path.relative_to(BACKEND).parts and pattern.search(path.read_text(encoding="utf-8"))
    }
    assert touching <= allowed, touching - allowed
