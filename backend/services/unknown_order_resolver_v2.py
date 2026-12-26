"""Worker-side resolution of live orders whose outcome is unknown (submit_unknown), at startup and every 5 minutes.

Each order is looked up by its client order id through the adapter of the exchange that placed it, through
LiveTradingServiceV2.resolve_unknown (the limits lock, one booking per fill, the halt release):

- operator orders (coinbase_exchange_v2, and every order placed before the exchange was recorded) through the
  operator adapter;
- coinbase_advanced and kraken orders through an adapter opened from the order owner's own active key
  (CredentialLoaderV2.adapter_for(order owner, exchange)), closed again after that one order.

An order is never re-submitted: the resolver only looks orders up, it has no path to an order placement. An order whose adapter cannot be had (an
unrecognized exchange, or an owner key that cannot be opened) stays submit_unknown, which keeps its member out of new
live orders through the existing pre-submit check, and the member and every admin get an alert, deduplicated for an
hour. Alerts and logs name exception classes only. One order's failure never stops the others.
"""

import logging
from datetime import datetime
from typing import Any

from services.alert_service import AlertService
from services.ccxt_adapter_v2 import SUPPORTED as MEMBER_KEY_EXCHANGES
from services.live_order_state_service_v2 import LiveOrderState
from services.live_trading_service_v2 import ALERT_DEDUPE_SECONDS, LiveTradingServiceV2

logger = logging.getLogger(__name__)

RESOLVE_INTERVAL_SECONDS = 300
RESOLVER_ACTOR = "unknown_order_resolver"
UNRESOLVABLE_ALERT = "live_order_unknown_unresolvable"


class UnknownOrderResolverV2:
    def __init__(self, db: Any, service: LiveTradingServiceV2, loader: Any = None):
        """loader is the worker's CredentialLoaderV2, or None when this process holds no credential private key."""
        self.db = db
        self.service = service
        self.loader = loader

    async def unknown_orders(self) -> list[dict[str, Any]]:
        return (
            await self.db.live_order_transitions.find({"is_latest": True, "state": LiveOrderState.SUBMIT_UNKNOWN.value}, {"_id": 0})
            .sort("created_at", 1)
            .to_list(None)
        )

    async def resolve_all(self, now: datetime) -> list[dict[str, Any]]:
        """Try every submit_unknown order once. Returns one result per order; nothing raises for one order."""
        results = []
        for order in await self.unknown_orders():
            live_order_id = order.get("order_id")
            try:
                results.append(await self.resolve_one(order, now))
            except Exception as exc:  # noqa: BLE001 - one order's failure never stops the others
                logger.error("could not resolve unknown live order %s: %s", live_order_id, type(exc).__name__)
                results.append(self._unresolved(order, "error", error=type(exc).__name__))
        return results

    async def resolve_one(self, order: dict[str, Any], now: datetime) -> dict[str, Any]:
        user_id, live_order_id = order["user_id"], order["order_id"]
        exchange = await self.service.order_exchange(live_order_id)
        if exchange == getattr(self.service.adapter, "adapter_name", None):
            return await self.service.resolve_unknown(user_id, live_order_id, now=now, resolved_by=RESOLVER_ACTOR)
        if exchange not in MEMBER_KEY_EXCHANGES:
            await self._alert_unresolvable(order, exchange, reason="unrecognized_exchange")
            return self._unresolved(order, "unrecognized_exchange", exchange=exchange)
        if self.loader is None:
            await self._alert_unresolvable(order, exchange, reason="credential_unavailable", error="NoCredentialOpener")
            return self._unresolved(order, "credential_unavailable", exchange=exchange, error="NoCredentialOpener")
        try:
            adapter = await self.loader.adapter_for(user_id, exchange)
        except Exception as exc:  # noqa: BLE001 - NoActiveCredential, CredentialSuspended, CredentialVaultError or worse
            # A key that cannot be opened proves nothing about the order: it stays unknown, never "not found".
            error = type(exc).__name__
            logger.error("no adapter for unknown live order %s: %s", live_order_id, error)
            await self._alert_unresolvable(order, exchange, reason="credential_unavailable", error=error)
            return self._unresolved(order, "credential_unavailable", exchange=exchange, error=error)
        try:
            return await self.service.resolve_unknown(user_id, live_order_id, adapter=adapter, now=now, resolved_by=RESOLVER_ACTOR)
        finally:
            try:
                await adapter.close()
            except Exception as exc:  # noqa: BLE001 - the adapter is dropped either way
                logger.warning("could not close the adapter of unknown live order %s: %s", live_order_id, type(exc).__name__)

    @staticmethod
    def _unresolved(order: dict[str, Any], resolution: str, **extra: Any) -> dict[str, Any]:
        return {
            "success": False,
            "status": LiveOrderState.SUBMIT_UNKNOWN.value,
            "live_order_id": order.get("order_id"),
            "user_id": order.get("user_id"),
            "resolution": resolution,
            **extra,
        }

    async def _alert_unresolvable(self, order: dict[str, Any], exchange: str, *, reason: str, error: str | None = None) -> None:
        live_order_id = order.get("order_id")
        context = {"live_order_id": live_order_id, "exchange": exchange, "reason": reason}
        if error:
            context["error"] = error
        try:
            await AlertService(self.db).emit_to_member_and_admins(
                order.get("user_id"),
                UNRESOLVABLE_ALERT,
                "critical",
                f"Live order {live_order_id} has an unknown outcome and cannot be looked up ({reason}); "
                "live orders stay blocked for this member until it is resolved",
                context,
                dedupe_seconds=ALERT_DEDUPE_SECONDS,
                dedupe_field="live_order_id",
            )
        except Exception as exc:  # noqa: BLE001 - best effort; the order stays unknown either way
            logger.error("could not alert on unknown live order %s: %s", live_order_id, type(exc).__name__)
