from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app_state import db, logger
from auth_core import (
    REFRESH_COOKIE,
    TokenResponse,
    UserCreate,
    UserLogin,
    clear_refresh_cookie,
    get_current_user,
    login,
    logout_all,
    refresh_session,
    signup,
    start_session,
)
from services.advanced_risk_manager import AdvancedRiskManager
from services.api_errors_v2 import error_envelope, request_id_from
from services.client_ip_v2 import client_ip
from services.live_limits_v2 import LiveLimits
from services.market_data_service import MarketDataService
from services.paper_execution_adapter_v2 import PaperExecutionAdapterV2
from services.portfolio_service_v2 import FILLED_STATUSES, PortfolioServiceV2
from services.refresh_token_service_v2 import RefreshTokenServiceV2

api_router = APIRouter(prefix="/api")

LEGACY_STARTING_CASH = 10000.0


class BotConfigUpdate(BaseModel):
    """Fields a user may change through POST /bot-config; only the fields sent are stored.

    There is no is_active field: only /bot/start and /bot/stop start or stop a bot
    (an is_active key in the body is ignored like any other unknown key).
    """

    model_config = ConfigDict(extra="ignore")
    capital_floor: float | None = None  # deprecated: accepted so old clients do not get 422, never stored
    symbols: list[str] | None = None
    max_daily_loss: float | None = Field(default=None, gt=0, le=0.10)
    max_drawdown_pct: float | None = Field(default=None, gt=0, le=0.25)
    max_position_notional: float | None = Field(default=None, ge=5, le=10000)
    cooldown_seconds: int | None = Field(default=None, ge=0, le=86400)
    risk_target_vol: float | None = None
    # The member's own live limits. Each may only lower the operator's cap (LIVE_MAX_*); a higher value gets 400.
    live_max_daily_loss_usd: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    live_max_daily_notional_usd: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    live_max_open_exposure_usd: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    live_max_orders_per_day: int | None = Field(default=None, ge=1)
    live_max_open_orders: int | None = Field(default=None, ge=1)

    @field_validator("symbols")
    @classmethod
    def validate_symbols(cls, symbols: list[str] | None) -> list[str] | None:
        if symbols is None:
            return symbols
        if not symbols:
            raise ValueError("symbols must not be empty")
        if len(set(symbols)) != len(symbols):
            raise ValueError("symbols must not repeat")
        unsupported = sorted(set(symbols) - PaperExecutionAdapterV2.SUPPORTED_SYMBOLS)
        if unsupported:
            raise ValueError(f"unsupported symbols: {', '.join(unsupported)}")
        return symbols


def portfolio() -> PortfolioServiceV2:
    return PortfolioServiceV2(db)


@api_router.post("/auth/signup", response_model=TokenResponse)
async def signup_route(user_data: UserCreate, request: Request, response: Response):
    token_response = await signup(user_data, client_ip(request))
    await start_session(response, token_response.user["id"])
    return token_response


@api_router.post("/auth/login", response_model=TokenResponse)
async def login_route(credentials: UserLogin, request: Request, response: Response):
    token_response = await login(credentials, client_ip(request))
    await start_session(response, token_response.user["id"])
    return token_response


@api_router.post("/auth/refresh", response_model=TokenResponse)
async def refresh_route(request: Request, response: Response):
    token_response = await refresh_session(request.cookies.get(REFRESH_COOKIE), response)
    if token_response is None:
        request_id = request_id_from(request)
        failure = JSONResponse(
            status_code=401,
            content=error_envelope(code="UNAUTHORIZED", message="Invalid refresh token", request_id=request_id, details={"status_code": 401}),
            headers={"X-Request-ID": request_id},
        )
        clear_refresh_cookie(failure)
        return failure
    return token_response


@api_router.post("/auth/logout")
async def logout_route(request: Request, response: Response):
    token = request.cookies.get(REFRESH_COOKIE)
    service = RefreshTokenServiceV2(db)
    family_id = await service.family_of(token) if token else None
    if family_id:
        await service.revoke_family(family_id)
    clear_refresh_cookie(response)
    return {"status": "ok"}


@api_router.post("/auth/logout-all")
async def logout_all_route(current_user: dict = Depends(get_current_user)):
    return await logout_all(current_user)


@api_router.get("/trades")
async def get_trades(current_user: dict = Depends(get_current_user)):
    return {"trades": await portfolio().get_trades(current_user["id"], limit=100)}


@api_router.get("/positions")
async def get_positions(current_user: dict = Depends(get_current_user)):
    return {"positions": await portfolio().mark_positions(current_user["id"])}


@api_router.get("/risk-metrics")
async def get_risk_metrics(current_user: dict = Depends(get_current_user)):
    metrics = await db.risk_metrics.find_one({"user_id": current_user["id"]}, {"_id": 0}, sort=[("timestamp", -1)])
    if not metrics:
        metrics = await portfolio().update_risk_snapshot(current_user["id"])
    metrics.pop("_id", None)
    return metrics


@api_router.get("/bot-config")
async def get_bot_config(current_user: dict = Depends(get_current_user)):
    return await db.bot_configs.find_one({"user_id": current_user["id"]}, {"_id": 0})


@api_router.post("/bot-config")
async def update_bot_config(config_update: BotConfigUpdate, current_user: dict = Depends(get_current_user)):
    user_id = current_user["id"]
    changes = config_update.model_dump(exclude_unset=True, exclude_none=True, exclude={"capital_floor"})
    above_cap = LiveLimits.above_cap(None, changes)
    if above_cap:
        caps = ", ".join(f"{field} may be at most {cap}" for field, cap in sorted(above_cap.items()))
        raise HTTPException(status_code=400, detail=f"live limits cannot exceed the operator's caps: {caps}")
    previous = await db.bot_configs.find_one({"user_id": user_id}, {"_id": 0}) or {}
    # Only fields whose value differs are recorded; a field never stored before has "from": None.
    recorded = {field: {"from": previous.get(field), "to": value} for field, value in changes.items() if previous.get(field) != value}
    now = datetime.now(UTC).isoformat()
    await db.bot_configs.update_one(
        {"user_id": user_id},
        {"$set": {**changes, "updated_at": now}, "$setOnInsert": {"is_active": False}},
        upsert=True,
    )
    if recorded:
        # Written only after the config update succeeded.
        await db.risk_settings_history.insert_one({"user_id": user_id, "changed_by": current_user["id"], "changes": recorded, "at": now})
    return {"status": "success", "config": await db.bot_configs.find_one({"user_id": user_id}, {"_id": 0})}


@api_router.get("/bot-config/history")
async def get_bot_config_history(limit: int = Query(default=100, ge=1, le=500), current_user: dict = Depends(get_current_user)):
    rows = await db.risk_settings_history.find({"user_id": current_user["id"]}, {"_id": 0}).sort("at", -1).to_list(limit)
    return {"history": rows}


@api_router.get("/market-analysis")
async def get_market_analysis(symbol: str = "BTC-USD", current_user: dict = Depends(get_current_user)):
    analysis = await db.market_analysis.find_one({"symbol": symbol}, {"_id": 0}, sort=[("timestamp", -1)])
    if not analysis:
        return {"message": "No analysis available yet"}
    return analysis


@api_router.get("/technical-indicators/{symbol}")
async def get_technical_indicators(symbol: str, current_user: dict = Depends(get_current_user)):
    analysis = await db.market_analysis.find_one({"symbol": symbol}, {"_id": 0}, sort=[("timestamp", -1)])
    if analysis and "technical_indicators" in analysis:
        return {
            "symbol": symbol,
            "technical_indicators": analysis["technical_indicators"],
            "technical_signals": analysis.get("technical_signals", {}),
            "timestamp": analysis.get("timestamp"),
        }
    return {"message": "No technical data available yet"}


@api_router.get("/market-data/{symbol}")
async def get_market_data(symbol: str, current_user: dict = Depends(get_current_user)):
    market = MarketDataService(db=db)
    try:
        return await market.get_current_price(symbol)
    except Exception as exc:
        logger.error("Error fetching market data: %s", exc)
        raise HTTPException(status_code=503, detail="Market data unavailable") from exc
    finally:
        await market.close()


@api_router.post("/bot/start")
async def start_bot(current_user: dict = Depends(get_current_user)):
    await portfolio().ensure_account_state(current_user["id"])
    await db.bot_configs.update_one(
        {"user_id": current_user["id"]},
        {"$set": {"is_active": True, "updated_at": datetime.now(UTC).isoformat()}},
    )
    logger.info("Bot activation requested for user %s", current_user["id"])
    return {"status": "Bot started", "is_active": True}


@api_router.post("/bot/stop")
async def stop_bot(current_user: dict = Depends(get_current_user)):
    await db.bot_configs.update_one(
        {"user_id": current_user["id"]},
        {"$set": {"is_active": False, "updated_at": datetime.now(UTC).isoformat()}},
    )
    logger.info("Bot stop requested for user %s", current_user["id"])
    return {"status": "Bot stopped", "is_active": False}


@api_router.get("/risk/advanced-assessment")
async def get_advanced_risk_assessment(current_user: dict = Depends(get_current_user)):
    metrics = await db.risk_metrics.find_one({"user_id": current_user["id"]}, {"_id": 0}, sort=[("timestamp", -1)])
    if not metrics:
        metrics = await portfolio().update_risk_snapshot(current_user["id"])
    positions = await portfolio().mark_positions(current_user["id"])
    recent_trades = await portfolio().get_trades(current_user["id"], limit=30)
    return AdvancedRiskManager().get_risk_assessment(metrics, positions, recent_trades)


@api_router.get("/performance/metrics")
async def get_performance_metrics(current_user: dict = Depends(get_current_user)):
    """Round-trip metrics over filled trades; pending claims and rejected attempts are not trades."""
    user_id = current_user["id"]
    filled = await db.trades_v2.find({"user_id": user_id, "status": {"$in": list(FILLED_STATUSES)}}, {"_id": 0}).to_list(None)
    # A round trip closes on a SELL; its realized_pnl decides the win.
    closed = [t for t in filled if t.get("side") == "SELL"]
    pnls = [float(t.get("realized_pnl") or 0.0) for t in closed]
    winning = [pnl for pnl in pnls if pnl > 0]
    losing = [pnl for pnl in pnls if pnl < 0]
    win_rate = (len(winning) / len(closed) * 100) if closed else 0
    total_profit = sum(winning)
    total_loss = sum(losing)
    metrics = await db.risk_metrics.find_one({"user_id": user_id}, {"_id": 0}, sort=[("timestamp", -1)])
    if not metrics:
        metrics = await portfolio().update_risk_snapshot(user_id)
    state = await db.portfolio_state.find_one({"user_id": user_id}, {"_id": 0}) or {}
    starting_cash = float(state.get("starting_cash") or LEGACY_STARTING_CASH)  # accounts opened before starting_cash was stored
    roi = (float(metrics.get("total_equity", starting_cash)) - starting_cash) / starting_cash * 100
    return {
        "total_trades": len(filled),
        "winning_trades": len(winning),
        "losing_trades": len(losing),
        "win_rate": round(win_rate, 2),
        "avg_profit": round(total_profit / len(winning), 2) if winning else 0,
        "avg_loss": round(total_loss / len(losing), 2) if losing else 0,
        "total_profit": round(total_profit, 2),
        "total_loss": round(total_loss, 2),
        "net_pnl": round(total_profit + total_loss, 2),
        "roi": round(roi, 2),
    }


@api_router.get("/dashboard/stats")
async def get_dashboard_stats(current_user: dict = Depends(get_current_user)):
    return await portfolio().get_dashboard_stats(current_user["id"])
