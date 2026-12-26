import json
import math
import os
from datetime import UTC, datetime
from typing import Any

import aiohttp

from services.coinbase_readonly_adapter_v2 import CoinbaseReadonlyAdapterV2, CoinbaseReadonlyError
from services.env_numbers_v2 import LIVE_ORDER_TIMEOUT_MAX_SECONDS
from services.exchange_adapter_v2 import ExchangeFill, OrderResult
from services.live_fill_recorder_v2 import symbol_currencies
from services.settings_v2 import parse_kill_switch

DEFAULT_LIVE_ORDER_TIMEOUT_SECONDS = 10.0


class CoinbaseLiveExecutionError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status


class CoinbaseLiveOrderUnknownOutcome(CoinbaseLiveExecutionError):
    """The order request was sent but its outcome is unknown.

    It may or may not exist on the exchange. Never retry it blind: look it up
    by client order id first.
    """


class CoinbaseLiveExecutionAdapterV2(CoinbaseReadonlyAdapterV2):
    """Coinbase Exchange live execution adapter.

    This class contains POST /orders plumbing. It must be reached only through
    LiveTradingServiceV2. The adapter retains its own fail-closed kill switch as
    a final protection against accidental direct live submission.
    """

    adapter_name = "coinbase_exchange_v2"
    kill_switch_env = "COINBASE_LIVE_ORDER_KILL_SWITCH"

    @classmethod
    def live_order_kill_switch_enabled(cls) -> bool:
        # Same parsing as SettingsV2.coinbase_live_order_kill_switch: on unless explicitly false.
        return parse_kill_switch(os.getenv(cls.kill_switch_env))

    @classmethod
    def assert_live_orders_not_killed(cls) -> None:
        if cls.live_order_kill_switch_enabled():
            raise CoinbaseLiveExecutionError(f"Live Coinbase order submission blocked by {cls.kill_switch_env}")

    @staticmethod
    def live_order_timeout_seconds() -> float:
        try:
            value = float(os.getenv("LIVE_ORDER_TIMEOUT_SECONDS", str(DEFAULT_LIVE_ORDER_TIMEOUT_SECONDS)))
        except ValueError:
            return DEFAULT_LIVE_ORDER_TIMEOUT_SECONDS
        if not math.isfinite(value) or value <= 0:
            return DEFAULT_LIVE_ORDER_TIMEOUT_SECONDS
        # Never past the cap settings load enforces: the live_limits lock must outlive the request.
        return min(value, float(LIVE_ORDER_TIMEOUT_MAX_SECONDS))

    async def _post_private(self, request_path: str, payload: dict[str, Any]) -> Any:
        self.assert_live_orders_not_killed()
        self.assert_credentials()
        body = json.dumps(payload, separators=(",", ":"))
        headers = self._headers("POST", request_path, body)
        timeout = aiohttp.ClientTimeout(total=self.live_order_timeout_seconds())
        # From here the request may have reached the exchange, so any failure is an unknown outcome.
        try:
            async with self.session_factory(timeout=timeout) as session:
                async with session.post(f"{self.base_url}{request_path}", headers=headers, data=body) as response:
                    status = response.status
                    try:
                        data = await response.json()
                    except Exception as exc:
                        raise CoinbaseLiveOrderUnknownOutcome(
                            f"Coinbase live POST {request_path} returned HTTP {status} with a body that is not JSON: {exc}",
                            status=status,
                        ) from exc
        except CoinbaseLiveOrderUnknownOutcome:
            raise
        except Exception as exc:
            raise CoinbaseLiveOrderUnknownOutcome(f"Coinbase live POST {request_path} outcome unknown: {type(exc).__name__}: {exc}") from exc
        if 400 <= status < 500:
            # A 4xx with a JSON body is a definite rejection: the exchange did not place the order.
            raise CoinbaseLiveExecutionError(f"Coinbase live POST {request_path} returned HTTP {status}: {data}", status=status)
        if status not in {200, 201} or not isinstance(data, dict):
            raise CoinbaseLiveOrderUnknownOutcome(f"Coinbase live POST {request_path} returned HTTP {status}: {data}", status=status)
        return data

    async def get_order_by_client_oid(self, client_oid: str) -> dict[str, Any] | None:
        """Read-only lookup by client order id. Returns None when the exchange has no such order."""
        if not client_oid:
            raise CoinbaseLiveExecutionError("client order id is required for an order lookup")
        try:
            data = await self._get_private(f"/orders/client:{client_oid}")
        except CoinbaseReadonlyError as exc:
            if exc.status == 404:
                return None
            raise CoinbaseLiveExecutionError(f"Coinbase order lookup for client_oid {client_oid} failed: {exc}", status=exc.status) from exc
        if not isinstance(data, dict):
            raise CoinbaseLiveExecutionError(f"Coinbase order lookup for client_oid {client_oid} returned a malformed body")
        return data

    async def fetch_order_by_client_id(self, client_order_id: str, symbol: str) -> OrderResult | None:
        """The ExchangeAdapter lookup, over get_order_by_client_oid. Never places anything.

        None exactly where get_order_by_client_oid returns None (HTTP 404: the exchange has no such order). Every
        other failure raises CoinbaseLiveExecutionError, as get_order_by_client_oid does, and so does an answer that
        cannot be read as this order.
        """
        data = await self.get_order_by_client_oid(client_order_id)
        if data is None:
            return None
        return self.order_result(data, symbol=symbol, client_order_id=client_order_id)

    async def fetch_balances(self) -> dict[str, float]:
        """The ExchangeAdapter balance read, over get_accounts (GET /accounts). Read-only; never places anything.

        Total balance (available plus hold) per currency of the operator's one shared account. Currencies with no
        balance are left out, as get_accounts leaves them out. Failures raise as get_accounts raises them.
        """
        totals: dict[str, float] = {}
        for account in await self.get_accounts():
            currency = str(account.get("currency") or "").upper()
            if not currency:
                raise CoinbaseLiveExecutionError("Coinbase accounts listed a balance without its currency")
            balance = float(account.get("balance") or 0.0)
            if not math.isfinite(balance):
                raise CoinbaseLiveExecutionError("Coinbase accounts listed a non-finite balance")
            totals[currency] = totals.get(currency, 0.0) + balance
        return totals

    @classmethod
    def order_result(cls, data: dict[str, Any], *, symbol: str, client_order_id: str) -> OrderResult:
        """An OrderResult from a Coinbase Exchange order, with today's normalize_order_response status mapping.

        Coinbase Exchange reports no per-trade ids here, so a final order with a fill carries one fill for its whole
        cumulative size, under trade id "order:<exchange order id>": the same identity the order path books under.
        Errors name the problem only, never the exchange's text.
        """
        side = str(data.get("side") or "").upper()
        if side not in ("BUY", "SELL"):
            raise CoinbaseLiveExecutionError("Coinbase order lookup returned an order without a buy or sell side")
        product = data.get("product_id")
        if product and str(product).upper() != str(symbol).upper():
            raise CoinbaseLiveExecutionError("Coinbase order lookup returned an order of another product")
        reported = data.get("client_oid")
        if reported and reported != client_order_id:
            raise CoinbaseLiveExecutionError("Coinbase order lookup returned an order with another client order id")
        order_id = str(data.get("id") or "")
        if not order_id:
            raise CoinbaseLiveExecutionError("Coinbase order lookup returned an order without an id")
        normalized = cls.normalize_order_response(data, symbol=symbol, side=side, requested={"client_order_id": client_order_id})
        filled = float(normalized["base_units"])
        cost = float(normalized["notional_usd"])
        fee = float(normalized["fee_usd"])
        if not all(math.isfinite(value) and value >= 0 for value in (filled, cost, fee)):
            raise CoinbaseLiveExecutionError("Coinbase order lookup returned a negative or non-finite size, value or fee")
        # A failed order placed nothing, like a rejected one. Anything not final stays open: never guessed final.
        status = {"filled": "filled", "canceled": "canceled", "rejected": "rejected", "failed": "rejected"}.get(normalized["status"])
        if status is None:
            status = "partially_filled" if filled > 0 else "open"
        fills: list[ExchangeFill] = []
        if status in ("filled", "canceled") and filled > 0:
            if cost <= 0:
                raise CoinbaseLiveExecutionError("Coinbase order lookup returned a filled order without its executed value")
            fills.append(
                ExchangeFill(
                    exchange=cls.adapter_name,
                    trade_id=f"order:{order_id}",
                    order_id=order_id,
                    client_order_id=client_order_id,
                    symbol=symbol,
                    side=side,
                    price=cost / filled,
                    base_units=filled,
                    quote_cost=cost,
                    fee_amount=fee,
                    fee_currency=symbol_currencies(symbol)[1],
                    filled_at=str(data.get("done_at") or datetime.now(UTC).isoformat()),
                )
            )
        return OrderResult(
            order_id=order_id,
            client_order_id=client_order_id,
            status=status,
            filled_base=filled,
            average_price=cost / filled if filled > 0 and cost > 0 else None,
            fills=fills,
        )

    @staticmethod
    def market_buy_payload(symbol: str, notional_usd: float, client_order_id: str | None = None) -> dict[str, Any]:
        payload = {"type": "market", "side": "buy", "product_id": symbol, "funds": str(round(float(notional_usd), 2))}
        if client_order_id:
            payload["client_oid"] = client_order_id
        return payload

    @staticmethod
    def market_sell_payload(symbol: str, base_units: float, client_order_id: str | None = None) -> dict[str, Any]:
        payload = {"type": "market", "side": "sell", "product_id": symbol, "size": str(round(float(base_units), 12))}
        if client_order_id:
            payload["client_oid"] = client_order_id
        return payload

    @staticmethod
    def normalize_order_response(data: dict[str, Any], *, symbol: str, side: str, requested: dict[str, Any]) -> dict[str, Any]:
        raw_status = str(data.get("status", "submitted") or "submitted").lower()
        status_map = {
            "open": "acknowledged",
            "pending": "acknowledged",
            "active": "acknowledged",
            "received": "acknowledged",
            "done": "filled" if float(data.get("filled_size", 0.0) or 0.0) > 0 else "canceled",
            "settled": "filled",
            "filled": "filled",
            "rejected": "rejected",
            "failed": "failed",
            "canceled": "canceled",
            "cancelled": "canceled",
        }
        normalized_status = status_map.get(raw_status, raw_status or "submitted")
        return {
            "success": normalized_status not in {"rejected", "failed", "canceled"},
            "order_id": data.get("id"),
            "client_order_id": data.get("client_oid") or requested.get("client_order_id"),
            "status": normalized_status,
            "broker_status": raw_status,
            "symbol": symbol,
            "side": side.upper(),
            "product_id": data.get("product_id", symbol),
            "filled_price": 0.0,
            "base_units": float(data.get("filled_size", 0.0) or 0.0),
            "notional_usd": float(data.get("executed_value", 0.0) or 0.0),
            "fee_usd": float(data.get("fill_fees", 0.0) or 0.0),
            "simulation": False,
            "paper_execution": False,
            "live_execution": True,
            "execution_adapter": CoinbaseLiveExecutionAdapterV2.adapter_name,
            "raw_response": data,
            "requested": requested,
        }

    async def place_market_buy(self, symbol: str, notional_usd: float, client_order_id: str | None = None, dry_run: bool = False) -> dict[str, Any]:
        requested = {"symbol": symbol, "side": "BUY", "notional_usd": round(float(notional_usd), 8), "client_order_id": client_order_id}
        payload = self.market_buy_payload(symbol, notional_usd, client_order_id=client_order_id)
        if dry_run:
            return {"success": True, "status": "dry_run", "broker_status": "dry_run", "symbol": symbol, "side": "BUY", "order_id": None, "client_order_id": client_order_id, "simulation": False, "live_execution": False, "execution_adapter": self.adapter_name, "requested": requested, "coinbase_payload_preview": payload}
        try:
            data = await self._post_private("/orders", payload)
        except CoinbaseReadonlyError as exc:
            raise CoinbaseLiveExecutionError(str(exc)) from exc
        return self.normalize_order_response(data, symbol=symbol, side="BUY", requested=requested)

    async def place_market_sell(self, symbol: str, base_units: float, client_order_id: str | None = None, dry_run: bool = False) -> dict[str, Any]:
        requested = {"symbol": symbol, "side": "SELL", "base_units": round(float(base_units), 12), "client_order_id": client_order_id}
        payload = self.market_sell_payload(symbol, base_units, client_order_id=client_order_id)
        if dry_run:
            return {"success": True, "status": "dry_run", "broker_status": "dry_run", "symbol": symbol, "side": "SELL", "order_id": None, "client_order_id": client_order_id, "simulation": False, "live_execution": False, "execution_adapter": self.adapter_name, "requested": requested, "coinbase_payload_preview": payload}
        try:
            data = await self._post_private("/orders", payload)
        except CoinbaseReadonlyError as exc:
            raise CoinbaseLiveExecutionError(str(exc)) from exc
        return self.normalize_order_response(data, symbol=symbol, side="SELL", requested=requested)
