"""M3 task 3 pre-review fix C3: a live order route answers an adapter failure with a fixed code and the exception
class only. The exception message (which may carry an exchange response body, a URL or a credential) never reaches
the response body."""

import os

os.environ.setdefault("DEBUG", "True")
os.environ.setdefault("JWT_SECRET", "test-secret-for-live-route-redaction-more-than-32-chars")
os.environ.setdefault("CORS_ORIGINS", "http://localhost:3000")
os.environ.setdefault("MARKET_DATA_SOURCE", "simulated")
os.environ.setdefault("TRADING_MODE", "paper")
os.environ.setdefault("RUNTIME_ROLE", "api")
os.environ.setdefault("API_EMBED_BOT_MANAGER", "false")
os.environ.setdefault("RUN_MONGO_INDEX_BOOTSTRAP", "false")

import httpx
import pytest
from fastapi import FastAPI, HTTPException

import api_routes_v3
from auth_core import get_current_user
from services.api_errors_v2 import http_exception_handler
from services.coinbase_live_execution_adapter_v2 import CoinbaseLiveExecutionError, CoinbaseLiveOrderUnknownOutcome
from services.live_trading_service_v2 import LiveTradingServiceV2

LEAK = "FAKE-ROUTE-SECRET-4c7d21"


def route_app() -> FastAPI:
    """Only the API router and the real HTTP error envelope, with a fixed caller: the route itself is under test."""
    app = FastAPI()
    app.include_router(api_routes_v3.api_router)
    app.add_exception_handler(HTTPException, http_exception_handler)
    app.dependency_overrides[get_current_user] = lambda: {"id": "route-redaction-user", "roles": ["member"]}
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "method", "body"),
    [
        ("/api/live-trading/market-buy", "place_market_buy", {"symbol": "BTC-USD", "notional_usd": 10.0, "dry_run": False}),
        (
            "/api/live-trading/market-sell",
            "place_market_sell",
            {"symbol": "BTC-USD", "base_units": 0.001, "reference_price": 50000.0, "dry_run": False},
        ),
    ],
    ids=["market_buy", "market_sell"],
)
@pytest.mark.parametrize(
    "error",
    [
        CoinbaseLiveExecutionError(f'Coinbase live POST /orders returned HTTP 400: {{"message": "bad key {LEAK}"}}', status=400),
        CoinbaseLiveOrderUnknownOutcome(f"Coinbase live POST /orders outcome unknown: TimeoutError: ?secret={LEAK}"),
    ],
    ids=["rejected", "unknown"],
)
async def test_an_adapter_error_never_puts_its_message_in_the_route_response(monkeypatch, path, method, body, error):
    async def failing(self, *args, **kwargs):
        raise error

    monkeypatch.setattr(LiveTradingServiceV2, method, failing)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=route_app()), base_url="http://testserver") as client:
        response = await client.post(path, json=body)

    assert response.status_code == 503, response.text
    assert LEAK not in response.text
    assert response.json()["error"]["message"] == f"LIVE_ORDER_ADAPTER_ERROR: {type(error).__name__}"
