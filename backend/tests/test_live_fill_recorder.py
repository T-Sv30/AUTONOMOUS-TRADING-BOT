"""M3 task 1: live exchange fills land in the member's live ledger book, apart from paper."""

import pytest
from test_live_unknown_outcome_v2 import FakeExchange, FakeResponse, build_service, place_buy

FILLED_BUY = {
    "id": "ex-buy-1",
    "status": "done",
    "filled_size": "0.0002",
    "executed_value": "10.0",
    "fill_fees": "0.01",
    "product_id": "BTC-USD",
    "side": "buy",
}


def live_entries(db):
    return [entry for entry in db.ledger_entries.docs if entry.get("book") == "live"]


@pytest.mark.asyncio
async def test_filled_manual_live_order_records_its_fill(monkeypatch):
    exchange = FakeExchange(post_outcome=FakeResponse(200, FILLED_BUY))
    fake_db, service = build_service(monkeypatch, exchange)

    result = await place_buy(fake_db, service)

    assert result["status"] == "filled", result
    client_order_id = result["order"]["client_order_id"]
    entries = live_entries(fake_db)
    assert sorted(entry["event_type"] for entry in entries) == ["BUY_FILL", "FEE"]
    assert {entry["client_order_id"] for entry in entries} == {client_order_id}
    assert {entry["trade_id"] for entry in entries} == {"order:ex-buy-1"}
    assert {entry["exchange"] for entry in entries} == {"coinbase_exchange_v2"}
    buy = next(entry for entry in entries if entry["event_type"] == "BUY_FILL")
    assert buy["base_delta"] == 0.0002
    assert buy["cash_delta"] == -10.0
    assert buy["fee_usd"] == 0.01
    assert [entry for entry in fake_db.ledger_entries.docs if entry.get("book") != "live"] == []
