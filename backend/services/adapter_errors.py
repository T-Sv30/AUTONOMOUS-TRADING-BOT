"""Adapter error hierarchy, re-exported as one import point for the live stack.

The canonical definitions live in ``services.exchange_adapter_v2`` (where the
``ExchangeAdapter`` protocol also lives, so paper and ccxt both see them). This
module is a pure compatibility shim: callers that only need the error hierarchy
import from here, and the queue/worker/resolver modules that are landing in
later chunks of M3 task 10a can depend on this narrow surface instead of the
whole adapter protocol module.

No behaviour. No new types. If a new adapter error is needed, define it in
``exchange_adapter_v2`` and add it to the re-export below.
"""

from services.exchange_adapter_v2 import (
    AdapterAuthError,
    AdapterAuthErrorAfterSend,
    AdapterError,
    AdapterFillsIncomplete,
    AdapterUnavailable,
    AdapterUnknownOutcome,
)

__all__ = [
    "AdapterAuthError",
    "AdapterAuthErrorAfterSend",
    "AdapterError",
    "AdapterFillsIncomplete",
    "AdapterUnavailable",
    "AdapterUnknownOutcome",
]
