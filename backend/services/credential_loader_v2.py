"""Worker-side credential loader: one exchange adapter per member, built from that member's own active key.

Key material is read only with the owner, the exchange and status "active" in the filter. The one other read is a
metadata probe whose projection excludes every encrypted field, used to tell a suspended key from a missing one.
The plaintext lives in a local dict for the duration of one adapter_for call and is dropped before it returns.
Errors raised here name the situation, never the key.
"""

from collections.abc import Callable
from typing import Any

from services.ccxt_adapter_v2 import CcxtAdapterV2
from services.credential_vault_v2 import CredentialOpener, CredentialVaultError
from services.exchange_adapter_v2 import ExchangeAdapter

# Metadata only: no "sealed" and no other secret field.
PROBE_PROJECTION = {"_id": 0, "id": 1, "status": 1, "created_at": 1}
SUSPENDED = "suspended"


class NoActiveCredential(Exception):
    """The member has no active key for this exchange."""


class CredentialSuspended(Exception):
    """The member's newest key for this exchange is suspended."""


class CredentialLoaderV2:
    def __init__(self, db: Any, opener: CredentialOpener | None, adapter_factory: Callable[..., ExchangeAdapter] = CcxtAdapterV2):
        if opener is None:
            raise ValueError("Credential loader needs the worker's opener; this process holds no credential private key")
        self.db = db
        self._opener = opener
        self._adapter_factory = adapter_factory

    async def adapter_for(self, user_id: str, exchange: str) -> ExchangeAdapter:
        credentials = self.db.exchange_credentials
        newest = await credentials.find_one({"user_id": user_id, "exchange": exchange}, PROBE_PROJECTION, sort=[("created_at", -1)])
        if newest and newest.get("status") == SUSPENDED:
            raise CredentialSuspended("The key for this exchange is suspended")
        record = await credentials.find_one({"user_id": user_id, "exchange": exchange, "status": "active"})
        if not record:
            raise NoActiveCredential("No active key for this exchange")
        secret = self._opener.open(record.get("sealed"))
        try:
            api_key, api_secret = secret.get("api_key"), secret.get("api_secret")
            if not isinstance(api_key, str) or not isinstance(api_secret, str):
                raise CredentialVaultError("Credential record is incomplete")
            return self._adapter_factory(exchange, api_key, api_secret)
        finally:
            secret.clear()
            del secret, record
