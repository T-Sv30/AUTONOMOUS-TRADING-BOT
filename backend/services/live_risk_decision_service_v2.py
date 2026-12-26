from datetime import UTC, datetime
from typing import Any


class LiveRiskDecisionServiceV2:
    """Persisted pre-submit risk decisions for manual live orders.

    This service does not replace the existing live gate. It records a durable,
    auditable risk decision object before live submission can proceed.
    """

    def __init__(self, db):
        self.db = db

    @staticmethod
    def utc_now() -> str:
        return datetime.now(UTC).isoformat()

    async def decide(
        self,
        *,
        user_id: str,
        symbol: str,
        side: str,
        notional_usd: float,
        request_id: str = "",
        checks: list[dict[str, Any]] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        checks = checks or []
        blocked = [check for check in checks if not check.get("passed", False)]
        decision = {
            "user_id": user_id,
            "symbol": str(symbol).upper().strip(),
            "side": str(side).upper().strip(),
            "notional_usd": round(float(notional_usd), 8),
            "decision": "block" if blocked else "allow",
            "reason": blocked[0].get("reason") if blocked else "all live risk checks passed",
            "checks": checks,
            "metadata": metadata or {},
            "request_id": request_id,
            "created_at": self.utc_now(),
            "version": "live_risk_decision_v2",
        }
        await self.db.live_risk_decisions.insert_one(dict(decision))  # copy: insert_one adds an ObjectId _id that breaks JSON responses
        return decision

    async def allow_basic_manual_order(
        self,
        *,
        user_id: str,
        symbol: str,
        side: str,
        notional_usd: float,
        max_notional_usd: float,
        allowed_symbols: list[str],
        request_id: str = "",
        metadata: dict[str, Any] | None = None,
        reference_price: float | None = None,
        live_limits: Any = None,
        limits_lock: dict[str, Any] | None = None,
        user_config: dict[str, Any] | None = None,
        live_order_id: str | None = None,
        enforce_live_limits: bool = False,
        base_units: float | None = None,
    ) -> dict[str, Any]:
        """Per-order checks, then, when enforce_live_limits, the cumulative live limits (services/live_limits_v2.py).

        Live limits need live_limits (a LiveLimitsServiceV2) and a held limits_lock; either missing blocks the order.
        base_units is a sell's size, which the live limits use to recognise a reduce-only exit.
        """
        checks = [
            {"name": "positive_notional", "passed": float(notional_usd) > 0, "reason": "order notional must be positive"},
            {"name": "max_notional", "passed": float(notional_usd) <= float(max_notional_usd), "reason": "order exceeds live max notional"},
            {"name": "symbol_allowlist", "passed": str(symbol).upper().strip() in {item.upper().strip() for item in allowed_symbols}, "reason": "symbol is not allowed for live trading"},
        ]
        metadata = dict(metadata or {})
        if reference_price is not None:
            metadata["reference_price"] = float(reference_price)
        if enforce_live_limits:
            checks.append(await self._live_limits_check(
                user_id=user_id,
                symbol=symbol,
                side=side,
                notional_usd=notional_usd,
                live_limits=live_limits,
                limits_lock=limits_lock,
                user_config=user_config,
                live_order_id=live_order_id,
                metadata=metadata,
                base_units=base_units,
            ))
        return await self.decide(
            user_id=user_id,
            symbol=symbol,
            side=side,
            notional_usd=notional_usd,
            checks=checks,
            request_id=request_id,
            metadata=metadata,
        )

    @staticmethod
    async def _live_limits_check(
        *,
        user_id: str,
        symbol: str,
        side: str,
        notional_usd: float,
        live_limits: Any,
        limits_lock: dict[str, Any] | None,
        user_config: dict[str, Any] | None,
        live_order_id: str | None,
        metadata: dict[str, Any],
        base_units: float | None = None,
    ) -> dict[str, Any]:
        if live_limits is None:
            return {"name": "live_limits", "passed": False, "reason": "live limits are not configured for this order"}
        if not (limits_lock and limits_lock.get("acquired")):
            return {"name": "live_limits", "passed": False, "reason": "another live order for this member is being checked; try again"}
        result = await live_limits.check(
            user_id,
            symbol,
            side,
            notional_usd,
            datetime.now(UTC),
            user_config=user_config,
            exclude_order_id=live_order_id,
            base_units=base_units,
        )
        metadata["live_limits"] = result.to_dict()
        if result.allowed:
            return {"name": "live_limits", "passed": True, "reason": "within the cumulative live limits"}
        return {"name": "live_limits", "passed": False, "reason": f"live limits breached: {', '.join(result.breached)}", "breached": list(result.breached)}
