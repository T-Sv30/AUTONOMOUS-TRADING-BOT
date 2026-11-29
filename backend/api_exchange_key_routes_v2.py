from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app_state import db
from auth_core import get_current_user
from services.credential_vault_v2 import sealer_from_settings
from services.exchange_credential_service_v2 import SUPPORTED_EXCHANGES, ExchangeCredentialServiceV2
from services.settings_v2 import SETTINGS

router = APIRouter(prefix="/api/exchange-keys")


def get_exchange_credential_service() -> ExchangeCredentialServiceV2:
    return ExchangeCredentialServiceV2(db, sealer_from_settings(SETTINGS), {name: cls() for name, cls in SUPPORTED_EXCHANGES.items()})


class ExchangeKeyConnect(BaseModel):
    model_config = ConfigDict(extra="ignore")
    exchange: str
    api_key: str = Field(min_length=1, max_length=4096)
    api_secret: SecretStr = Field(min_length=1, max_length=4096)
    label: str | None = Field(default=None, max_length=64)


@router.post("")
async def connect_key(
    body: ExchangeKeyConnect,
    user: dict[str, Any] = Depends(get_current_user),
    service: ExchangeCredentialServiceV2 = Depends(get_exchange_credential_service),
):
    return await service.connect(user["id"], body.exchange, body.api_key, body.api_secret.get_secret_value(), body.label)


@router.get("")
async def list_keys(user: dict[str, Any] = Depends(get_current_user), service: ExchangeCredentialServiceV2 = Depends(get_exchange_credential_service)):
    return {"keys": await service.list(user["id"])}


@router.delete("/{credential_id}")
async def delete_key(credential_id: str, user: dict[str, Any] = Depends(get_current_user), service: ExchangeCredentialServiceV2 = Depends(get_exchange_credential_service)):
    if not await service.delete(user["id"], credential_id):
        raise HTTPException(status_code=404, detail="Key not found")
    return {"status": "deleted", "id": credential_id}
