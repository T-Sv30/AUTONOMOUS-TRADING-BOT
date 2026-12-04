"""M3 task 1: live exchange fills land in the member's live ledger book, apart from paper."""

import hashlib

import pytest
from fakes import FakeDB
from test_live_unknown_outcome_v2 import USER, FakeExchange, FakeResponse, active_user_halts, build_service, place_buy, unknown_order

from services.ledger_service_v2 import LIVE_BOOK, PAPER_BOOK, LedgerServiceV2
from services.live_approval_challenge_service_v2 import LiveApprovalChallengeServiceV2
from services.live_fill_recorder_v2 import ExchangeFill, LiveFillRecorderV2, LiveLedgerError
from services.mongo_indexes_v2 import MongoIndexServiceV2
from services.portfolio_service_v2 import PortfolioServiceV2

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


async def indexed_db() -> FakeDB:
    """A fake db carrying the real indexes, so uniq_live_fill_trade rejects duplicates as Mongo would."""
    db = FakeDB()
    await MongoIndexServiceV2(db).ensure_indexes()
    return db


def fill(trade_id="t-1", side="BUY", price=50000.0, base_units=0.001, fee=0.05, fee_currency="USD", **overrides) -> ExchangeFill:
    values = {
        "exchange": "coinbase_exchange_v2",
        "trade_id": trade_id,
        "order_id": f"ex-{trade_id}",
        "client_order_id": f"client-{trade_id}",
        "symbol": "BTC-USD",
        "side": side,
        "price": price,
        "base_units": base_units,
        "quote_cost": round(price * base_units, 8),
        "fee_amount": fee,
        "fee_currency": fee_currency,
        "filled_at": "2026-11-29T10:00:00+00:00",
    }
    values.update(overrides)
    return ExchangeFill(**values)


@pytest.mark.asyncio
async def test_buy_fill_writes_live_book_entries_and_leaves_paper_untouched():
    db = await indexed_db()
    portfolio = PortfolioServiceV2(db)
    await portfolio.ensure_account_state("user-1", starting_cash=1000.0)
    await portfolio.record_buy_fill("user-1", "BTC-USD", 100.0, 1.0, 100.0, 0.1, order={"order_id": "paper-1"})
    ledger = LedgerServiceV2(db)
    paper_before = await ledger.rebuild_from_ledger("user-1", starting_cash=1000.0, book=PAPER_BOOK)
    recorder = LiveFillRecorderV2(db)

    written = await recorder.record("user-1", fill(), live_order_id="live-1")

    assert [entry["event_type"] for entry in written] == ["BUY_FILL", "FEE"]
    assert {entry["book"] for entry in written} == {LIVE_BOOK}
    paper_after = await ledger.rebuild_from_ledger("user-1", starting_cash=1000.0, book=PAPER_BOOK)
    assert {k: v for k, v in paper_after.items() if k != "rebuilt_at"} == {k: v for k, v in paper_before.items() if k != "rebuilt_at"}
    assert (await portfolio.reconcile_with_ledger("user-1", starting_cash=1000.0))["status"] == "ok"
    assert await recorder.live_position("user-1", "BTC-USD") == {"base_units": 0.001, "cost_basis": 50.0, "avg_cost": 50000.0}
    live = await ledger.rebuild_from_ledger("user-1", starting_cash=0.0, book=LIVE_BOOK)
    assert live["cash_balance"] == -50.0
    assert [entry["book"] for entry in await ledger.list_entries("user-1", book=LIVE_BOOK)] == [LIVE_BOOK, LIVE_BOOK]
    assert all(entry["book"] == PAPER_BOOK for entry in await ledger.list_entries("user-1"))


@pytest.mark.asyncio
async def test_same_trade_id_is_recorded_once():
    db = await indexed_db()
    recorder = LiveFillRecorderV2(db)

    first = await recorder.record("user-1", fill(), live_order_id="live-1")
    second = await recorder.record("user-1", fill(), live_order_id="live-1")

    assert len(first) == 2
    assert second is None
    assert len(live_entries(db)) == 2


@pytest.mark.asyncio
async def test_a_retry_after_a_crash_between_inserts_writes_only_the_missing_entries():
    db = await indexed_db()
    recorder = LiveFillRecorderV2(db)
    await recorder.record("user-1", fill("t-buy", base_units=0.002), live_order_id="live-1")
    insert_one = db.ledger_entries.insert_one
    calls = {"n": 0}

    async def crash_on_second_insert(doc):
        calls["n"] += 1
        if calls["n"] == 2:
            raise ConnectionError("process died between inserts")
        return await insert_one(doc)

    db.ledger_entries.insert_one = crash_on_second_insert
    sell = fill("t-sell", side="SELL", price=60000.0, base_units=0.002, fee=0.1)
    with pytest.raises(ConnectionError):
        await recorder.record("user-1", sell, live_order_id="live-2")
    db.ledger_entries.insert_one = insert_one
    assert sorted(e["event_type"] for e in live_entries(db) if e["trade_id"] == "t-sell") == ["SELL_FILL"]

    healed = await recorder.record("user-1", sell, live_order_id="live-2")

    assert sorted(entry["event_type"] for entry in healed) == ["FEE", "REALIZED_PNL"]
    sell_entries = [e for e in live_entries(db) if e["trade_id"] == "t-sell"]
    assert sorted(e["event_type"] for e in sell_entries) == ["FEE", "REALIZED_PNL", "SELL_FILL"]
    pnl = next(e for e in sell_entries if e["event_type"] == "REALIZED_PNL")
    assert pnl["realized_pnl"] == round(120.0 - 100.0 - 0.1, 8)
    assert await recorder.record("user-1", sell, live_order_id="live-2") is None
    assert (await recorder.live_position("user-1", "BTC-USD"))["base_units"] == 0.0


@pytest.mark.asyncio
async def test_partial_fill_then_cancel_records_only_the_filled_part(monkeypatch):
    exchange = FakeExchange(post_outcome=None)
    fake_db, service = build_service(monkeypatch, exchange)
    await MongoIndexServiceV2(fake_db).ensure_indexes()
    # An order for 0.002 BTC filled 0.0005 BTC in one trade, then the rest was cancelled.
    response = {"id": "ex-partial", "status": "canceled", "filled_size": "0.0005", "executed_value": "25.0", "fill_fees": "0.025", "product_id": "BTC-USD"}
    order = service.adapter.normalize_order_response(response, symbol="BTC-USD", side="BUY", requested={"base_units": 0.002, "client_order_id": "c-partial"})

    result = await service._record_live_fill(user_id=USER, live_order_id="live-partial", order=order)

    assert result["status"] == "recorded", result
    position = await LiveFillRecorderV2(fake_db).live_position(USER, "BTC-USD")
    assert position["base_units"] == 0.0005
    assert position["avg_cost"] == 50000.0
    fees = [entry["fee_usd"] for entry in live_entries(fake_db) if entry["event_type"] == "FEE"]
    assert fees == [0.025]


@pytest.mark.asyncio
async def test_sell_realizes_pnl_against_live_average_cost():
    db = await indexed_db()
    recorder = LiveFillRecorderV2(db)
    await recorder.record("user-1", fill("b1", price=50000.0, fee=0.0), live_order_id="live-1")
    await recorder.record("user-1", fill("b2", price=60000.0, fee=0.0), live_order_id="live-2")

    written = await recorder.record("user-1", fill("s1", side="SELL", price=58000.0, fee=0.10), live_order_id="live-3")

    pnl = next(entry for entry in written if entry["event_type"] == "REALIZED_PNL")
    assert pnl["realized_pnl"] == 2.90
    sell = next(entry for entry in written if entry["event_type"] == "SELL_FILL")
    assert sell["cost_basis_delta"] == -55.0
    assert sell["cash_delta"] == 57.9
    assert await recorder.live_position("user-1", "BTC-USD") == {"base_units": 0.001, "cost_basis": 55.0, "avg_cost": 55000.0}
    rebuilt = await LedgerServiceV2(db).rebuild_from_ledger("user-1", starting_cash=0.0, book=LIVE_BOOK)
    assert rebuilt["realized_pnl"] == 2.9


@pytest.mark.asyncio
async def test_sell_larger_than_live_position_records_nothing_and_raises():
    db = await indexed_db()
    recorder = LiveFillRecorderV2(db)
    await recorder.record("user-1", fill("b1", base_units=0.001), live_order_id="live-1")
    before = len(db.ledger_entries.docs)

    with pytest.raises(LiveLedgerError, match="sell exceeds live position"):
        await recorder.record("user-1", fill("s1", side="SELL", base_units=0.0011), live_order_id="live-2")

    assert len(db.ledger_entries.docs) == before


@pytest.mark.asyncio
async def test_fee_in_base_currency_is_converted_and_unknown_currency_raises():
    db = await indexed_db()
    recorder = LiveFillRecorderV2(db)

    written = await recorder.record("user-1", fill("b1", price=50000.0, fee=0.000002, fee_currency="BTC"), live_order_id="live-1")
    fee_entry = next(entry for entry in written if entry["event_type"] == "FEE")
    assert fee_entry["fee_usd"] == 0.1
    # The fee was taken out of the coins received: 0.001 bought, 0.000998 held, at the full 50 USD cost.
    assert await recorder.live_position("user-1", "BTC-USD") == {"base_units": 0.000998, "cost_basis": 50.0, "avg_cost": round(50.0 / 0.000998, 8)}

    before = len(db.ledger_entries.docs)
    with pytest.raises(LiveLedgerError, match="fee currency"):
        await recorder.record("user-1", fill("b2", fee=0.1, fee_currency="EUR"), live_order_id="live-2")
    assert len(db.ledger_entries.docs) == before


@pytest.mark.asyncio
async def test_paper_entry_ids_are_unchanged_by_books():
    # Paper ids hash exactly the material they hashed before the book field existed.
    db = FakeDB()
    [buy, _] = await LedgerServiceV2(db).record_buy_fill("user-1", "BTC-USD", 100.0, 1.0, 100.0, 0.1, order={"order_id": "o-1", "client_order_id": "c-1"})
    material = "|".join(["user-1", "BUY_FILL", "BTC-USD", "BUY", "c-1", "o-1", "100.0", "1.0", "1"])

    assert buy["book"] == PAPER_BOOK
    assert buy["entry_id"] == hashlib.sha256(material.encode("utf-8")).hexdigest()
    assert "trade_id" not in buy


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
    assert (await LiveFillRecorderV2(fake_db).live_position(USER, "BTC-USD"))["base_units"] == 0.0002
    assert result["live_ledger"]["status"] == "recorded"


@pytest.mark.asyncio
async def test_resolving_an_unknown_order_that_filled_records_its_fill(monkeypatch):
    exchange, fake_db, service, order_id = await unknown_order(monkeypatch, FakeResponse(200, FILLED_BUY))
    await MongoIndexServiceV2(fake_db).ensure_indexes()

    resolved = await service.resolve_unknown(USER, order_id)
    again = await service._record_live_fill(user_id=USER, live_order_id=order_id, order=resolved["order"])

    assert resolved["live_ledger"]["status"] == "recorded", resolved
    assert sorted(entry["event_type"] for entry in live_entries(fake_db)) == ["BUY_FILL", "FEE"]
    assert again["status"] == "already_recorded"
    assert len(live_entries(fake_db)) == 2


@pytest.mark.asyncio
async def test_a_fill_the_ledger_cannot_book_halts_the_member(monkeypatch):
    sold = {"id": "ex-sell-1", "status": "done", "filled_size": "0.0002", "executed_value": "10.0", "fill_fees": "0.01", "product_id": "BTC-USD", "side": "sell"}
    exchange = FakeExchange(post_outcome=FakeResponse(200, sold))
    fake_db, service = build_service(monkeypatch, exchange)
    challenge = await LiveApprovalChallengeServiceV2(fake_db).create_challenge(
        user_id=USER, side="SELL", symbol="BTC-USD", base_units=0.0002, reference_price=50000.0
    )

    # Nothing was bought live, so the live book cannot cover this sell.
    result = await service.place_market_sell(USER, "BTC-USD", 0.0002, 50000.0, approval_token=challenge["approval_token"])

    assert result["live_ledger"]["status"] == "halted", result
    assert live_entries(fake_db) == []
    halts = active_user_halts(fake_db)
    assert [halt["reason"] for halt in halts] == [service.live_ledger_halt_reason(result["live_order_id"])]
    assert any(alert["type"] == "live_ledger_error" and alert["severity"] == "critical" for alert in fake_db.alerts.docs)
    assert any(audit.get("live_ledger", {}) and audit["live_ledger"]["status"] == "halted" for audit in fake_db.live_order_audits.docs)
    next_challenge = await LiveApprovalChallengeServiceV2(fake_db).create_challenge(user_id=USER, side="BUY", symbol="BTC-USD", notional_usd=10.0)
    blocked = await service.place_market_buy(USER, "BTC-USD", 10.0, approval_token=next_challenge["approval_token"])
    # The live book is missing the sell, so the live limits cannot be computed and fail closed before pre-submit.
    assert blocked["status"] == "blocked", blocked
    assert blocked["risk_decision"]["metadata"]["live_limits"]["breached"] == ["usage_unavailable"]
    assert len(exchange.posts) == 1


@pytest.mark.asyncio
async def test_a_base_currency_fee_on_a_sell_removes_the_fee_units_too():
    db = await indexed_db()
    recorder = LiveFillRecorderV2(db)
    await recorder.record("user-1", fill("b1", price=50000.0, fee=0.000002, fee_currency="BTC"), live_order_id="live-1")
    before = len(db.ledger_entries.docs)

    # 0.000997 sold plus a 0.000002 BTC fee is 0.000999, more than the 0.000998 held.
    with pytest.raises(LiveLedgerError, match="sell exceeds live position"):
        await recorder.record("user-1", fill("s0", side="SELL", price=60000.0, base_units=0.000997, fee=0.000002, fee_currency="BTC"), live_order_id="live-2")
    assert len(db.ledger_entries.docs) == before

    written = await recorder.record(
        "user-1", fill("s1", side="SELL", price=60000.0, base_units=0.000996, fee=0.000002, fee_currency="BTC"), live_order_id="live-3"
    )

    assert await recorder.live_position("user-1", "BTC-USD") == {"base_units": 0.0, "cost_basis": 0.0, "avg_cost": 0.0}
    pnl = next(entry for entry in written if entry["event_type"] == "REALIZED_PNL")
    # The fee coins carry their share of the cost basis, so the fee is not subtracted a second time.
    assert pnl["realized_pnl"] == round(59.76 - 50.0, 8)


@pytest.mark.asyncio
async def test_a_dust_sell_against_no_live_position_raises_a_ledger_error():
    db = await indexed_db()
    recorder = LiveFillRecorderV2(db)

    with pytest.raises(LiveLedgerError, match="sell exceeds live position"):
        await recorder.record("user-1", fill("s-dust", side="SELL", base_units=1e-13, quote_cost=0.01, fee=0.0), live_order_id="live-1")
    assert live_entries(db) == []


@pytest.mark.asyncio
async def test_a_ledger_write_failure_during_a_live_buy_halts_the_member(monkeypatch):
    exchange = FakeExchange(post_outcome=FakeResponse(200, FILLED_BUY))
    fake_db, service = build_service(monkeypatch, exchange)

    async def mongo_down(doc):
        raise ConnectionError("ledger write failed")

    fake_db.ledger_entries.insert_one = mongo_down

    result = await place_buy(fake_db, service)

    assert "raised" not in result, result
    assert result["status"] == "filled"
    assert result["live_ledger"]["status"] == "halted"
    assert "ConnectionError" in result["live_ledger"]["error"]
    assert [halt["reason"] for halt in active_user_halts(fake_db)] == [service.live_ledger_halt_reason(result["live_order_id"])]
    assert any(alert["type"] == "live_ledger_error" and alert["severity"] == "critical" for alert in fake_db.alerts.docs)
    assert any((audit.get("live_ledger") or {}).get("status") == "halted" for audit in fake_db.live_order_audits.docs)


# --- Batch A gate fix round 1 ---------------------------------------------------------------------------------------

FAKE_SECRET = "FAKE-SECRET-7f3a9c"


async def filled_buy(self, symbol, notional_usd, client_order_id=None, dry_run=False):
    # The order dict names some other exchange; only the adapter's own name may be booked.
    return {
        "success": True,
        "status": "filled",
        "order_id": "ex-pin-1",
        "client_order_id": client_order_id,
        "symbol": symbol,
        "side": "BUY",
        "base_units": 0.0002,
        "notional_usd": 10.0,
        "fee_usd": 0.01,
        "exchange": "some-other-exchange",
        "execution_adapter": "some-other-adapter",
    }


class NamedAdapter:
    adapter_name = "coinbase_exchange_v2"
    place_market_buy = filled_buy


class NamelessAdapter:
    place_market_buy = filled_buy


@pytest.mark.asyncio
async def test_a_live_fill_is_booked_under_the_adapters_own_name(monkeypatch):
    fake_db, service = build_service(monkeypatch, FakeExchange(post_outcome=FakeResponse(200, FILLED_BUY)))
    service.adapter = NamedAdapter()

    result = await place_buy(fake_db, service)

    assert result["live_ledger"]["status"] == "recorded", result
    assert {entry["exchange"] for entry in live_entries(fake_db)} == {"coinbase_exchange_v2"}


@pytest.mark.asyncio
async def test_a_fill_from_an_adapter_without_a_name_is_not_booked_and_halts(monkeypatch):
    fake_db, service = build_service(monkeypatch, FakeExchange(post_outcome=FakeResponse(200, FILLED_BUY)))
    service.adapter = NamelessAdapter()

    result = await place_buy(fake_db, service)

    assert result["live_ledger"]["status"] == "halted", result
    assert live_entries(fake_db) == []
    assert [halt["reason"] for halt in active_user_halts(fake_db)] == [service.live_ledger_halt_reason(result["live_order_id"])]


@pytest.mark.asyncio
async def test_a_booking_failure_keeps_exception_text_out_of_the_audit_the_alert_and_the_response(monkeypatch):
    exchange = FakeExchange(post_outcome=FakeResponse(200, FILLED_BUY))
    fake_db, service = build_service(monkeypatch, exchange)

    async def leaky_insert(doc):
        raise ConnectionError(f"mongodb://bot:{FAKE_SECRET}@db.example/ledger write failed")

    fake_db.ledger_entries.insert_one = leaky_insert

    result = await place_buy(fake_db, service)

    assert result["live_ledger"]["status"] == "halted", result
    assert result["live_ledger"]["error"].startswith("ConnectionError")
    assert FAKE_SECRET not in repr(result)
    assert FAKE_SECRET not in repr(fake_db.live_order_audits.docs)
    assert FAKE_SECRET not in repr(fake_db.alerts.docs)


# Task 3 carry-over (Task 1 ruling I3): one trade-id source per order. An order booked under a synthetic
# "order:" / "client_order:" trade id must never also be booked under a real exchange trade id, or the reverse:
# the ledger's unique index keys on the trade id, so a second source would book the same fill twice.


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first", "second"),
    [
        ({"trade_id": "order:ex-9", "order_id": "ex-9"}, {"trade_id": "real-9", "order_id": "ex-9"}),
        ({"trade_id": "real-9", "order_id": "ex-9"}, {"trade_id": "order:ex-9", "order_id": "ex-9"}),
        ({"trade_id": "client_order:client-9", "order_id": None}, {"trade_id": "real-9", "order_id": "ex-9"}),
        ({"trade_id": "real-9", "order_id": "ex-9"}, {"trade_id": "client_order:client-9", "order_id": None}),
        ({"trade_id": "order:ex-9", "order_id": "ex-9"}, {"trade_id": "client_order:client-9", "order_id": "ex-9"}),
    ],
    ids=["synthetic_then_real", "real_then_synthetic", "client_synthetic_then_real", "real_then_client_synthetic", "two_synthetics"],
)
async def test_one_order_is_never_booked_under_two_trade_id_sources(first, second):
    db = await indexed_db()
    recorder = LiveFillRecorderV2(db)
    await recorder.record("user-1", fill(**{"client_order_id": "client-9", **first}), live_order_id="live-9")

    with pytest.raises(LiveLedgerError):
        await recorder.record("user-1", fill(**{"client_order_id": "client-9", **second}), live_order_id="live-9")

    assert {entry["trade_id"] for entry in live_entries(db)} == {first["trade_id"]}
    assert len(live_entries(db)) == 2


@pytest.mark.asyncio
async def test_several_real_trades_of_one_order_and_a_synthetic_replay_still_book():
    db = await indexed_db()
    recorder = LiveFillRecorderV2(db)

    await recorder.record("user-1", fill("real-a", order_id="ex-7", client_order_id="client-7", base_units=0.001), live_order_id="live-7")
    await recorder.record("user-1", fill("real-b", order_id="ex-7", client_order_id="client-7", base_units=0.002), live_order_id="live-7")
    await recorder.record("user-1", fill("order:ex-8", order_id="ex-8", client_order_id="client-8"), live_order_id="live-8")
    replay = await recorder.record("user-1", fill("order:ex-8", order_id="ex-8", client_order_id="client-8"), live_order_id="live-8")

    assert replay is None
    assert sorted({entry["trade_id"] for entry in live_entries(db)}) == ["order:ex-8", "real-a", "real-b"]
    # The same ids on another member or another exchange are a different order.
    await recorder.record("user-2", fill("real-c", order_id="ex-8", client_order_id="client-8"), live_order_id="live-x")
    await recorder.record("user-1", fill("real-d", exchange="kraken", order_id="ex-8", client_order_id="client-8"), live_order_id="live-y")
