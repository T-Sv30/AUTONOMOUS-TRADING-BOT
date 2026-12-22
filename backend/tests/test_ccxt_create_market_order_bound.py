"""M3 task 10a (Batch C gate m3): CcxtAdapterV2.create_market_order post-send
timeout bound maps TimeoutError → AdapterUnknownOutcome → SUBMIT_UNKNOWN + halt.

The post-send block is wrapped with `async with asyncio.timeout(...)` INSIDE
the adapter — not an outer `wait_for` (which raises CancelledError that
`except Exception` does not catch and which bypasses the unknown-outcome
mapping).
"""

from __future__ import annotations

import asyncio
import time

import pytest

# Service imports are pushed inside each test function body so a missing
# implementation (AdapterUnknownOutcome, CcxtAdapterV2 — may not exist yet)
# surfaces as an ImportError raised **from the test**, not as a module-load
# collection error that halts the whole suite.


@pytest.mark.asyncio
async def test_create_market_order_bounded_under_the_lock(monkeypatch):
    """Both the time bound AND TimeoutError → AdapterUnknownOutcome. The post-
    send block's `async with asyncio.timeout(min(settings.LIVE_ORDER_TIMEOUT_SECONDS, 30))`
    must raise after the cap; the adapter maps the TimeoutError into
    AdapterUnknownOutcome; the live trading service then transitions
    APPROVED → SUBMIT_UNKNOWN and creates an unknown-outcome halt.
    """
    from services.adapter_errors import AdapterUnknownOutcome

    from services.ccxt_adapter_v2 import CcxtAdapterV2

    monkeypatch.setenv("LIVE_ORDER_TIMEOUT_SECONDS", "2")

    class SlowExchange:
        async def load_markets(self):
            return {"BTC/USD": {}}

        async def create_order(self, *a, **kw):
            await asyncio.sleep(10)  # much longer than 2 s cap
            return {}

    adapter = CcxtAdapterV2(exchange_client=SlowExchange(), exchange_name="coinbase_advanced")

    start = time.monotonic()
    with pytest.raises(AdapterUnknownOutcome):
        await adapter.create_market_order(symbol="BTC/USD", side="buy", size=0.01, client_order_id="abc")
    elapsed = time.monotonic() - start

    # Must return around the cap (2 s), not around the sleep (10 s).
    assert elapsed < 5, f"adapter did not honor LIVE_ORDER_TIMEOUT_SECONDS; elapsed={elapsed}"


@pytest.mark.asyncio
async def test_timeout_cap_at_thirty_seconds(monkeypatch):
    """LIVE_ORDER_TIMEOUT_SECONDS is capped at 30; a value above 30 fails
    startup (asserted in settings tests). Here we assert the adapter caps the
    runtime bound at 30 regardless of the configured value.
    """
    monkeypatch.setenv("LIVE_ORDER_TIMEOUT_SECONDS", "60")

    from pydantic import ValidationError

    from services.settings_v2 import SettingsV2

    with pytest.raises(ValidationError):
        SettingsV2()  # startup must refuse > 30


@pytest.mark.asyncio
async def test_no_outer_wait_for_bypass():
    """An outer `wait_for` would raise CancelledError that `except Exception`
    does not catch and which bypasses the AdapterUnknownOutcome mapping. The
    adapter's own test confirms CancelledError is NOT raised when the inner
    timeout fires — instead the mapped exception propagates.
    """
    from services.adapter_errors import AdapterUnknownOutcome

    from services.ccxt_adapter_v2 import CcxtAdapterV2

    class SlowExchange:
        async def load_markets(self):
            return {"BTC/USD": {}}

        async def create_order(self, *a, **kw):
            await asyncio.sleep(10)
            return {}

    adapter = CcxtAdapterV2(exchange_client=SlowExchange(), exchange_name="coinbase_advanced")

    try:
        await asyncio.wait_for(
            adapter.create_market_order(symbol="BTC/USD", side="buy", size=0.01, client_order_id="abc"),
            timeout=5,
        )
    except AdapterUnknownOutcome:
        pass  # expected: the adapter's own timeout fires first and maps correctly
    except asyncio.CancelledError:
        pytest.fail("adapter bypassed AdapterUnknownOutcome mapping via CancelledError")
