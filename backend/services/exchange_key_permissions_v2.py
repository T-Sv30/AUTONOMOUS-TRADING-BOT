"""Ask an exchange what an API key can do, before the key is stored.

Nothing here logs or echoes key material. Every failure raises a KeyCheckError
with a fixed message, chained with ``from None`` so no secret sits in
``__cause__`` or ``__context__``'s display.

A failure is one of two KeyCheckError subclasses. KeyRejected is the key's own
fault (bad format, revoked, refused). KeyCheckUnavailable is the exchange's
(timeout, 5xx, rate limit, an answer that cannot be read). M2's connect path
catches KeyCheckError and treats both alike; the stored-key re-check (M3) does not.
"""

import base64
import binascii
import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass

import aiohttp
import jwt
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import load_pem_private_key

COINBASE_KEY_FORMAT_MESSAGE = "Coinbase keys must be a CDP key name with an EC private key"
COINBASE_CHECK_FAILED_MESSAGE = "Coinbase permission check failed"
COINBASE_PERMISSIONS_PATH = "/api/v3/brokerage/key_permissions"
_KEY_NAME_RE = re.compile(r"^organizations/[A-Za-z0-9._-]+/apiKeys/[A-Za-z0-9._-]+$")


@dataclass(frozen=True)
class KeyPermissions:
    can_view: bool
    can_trade: bool
    can_withdraw: bool
    raw: list[str]
    ip_allowlist: list[str] | None = None


class KeyCheckError(Exception):
    """The key could not be verified or is unusable. The message never holds key material."""


class KeyRejected(KeyCheckError):
    """The key's own fault: malformed, revoked, invalid or refused by the exchange."""


class KeyCheckUnavailable(KeyCheckError):
    """The exchange's fault: timeout, 5xx, rate limit or an unreadable answer. The key may still be good."""


# HTTP statuses that mean the exchange refused this key. Any other non-200 status is the exchange's fault.
AUTH_REFUSED_STATUSES = frozenset({401, 403})


class CoinbaseAdvancedKeyChecker:
    def __init__(self, session_factory=aiohttp.ClientSession, base_url: str = "https://api.coinbase.com", timeout_seconds: float = 10.0):
        self.session_factory = session_factory
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds

    @staticmethod
    def _load_private_key(api_key: str, api_secret: str) -> ec.EllipticCurvePrivateKey:
        if not isinstance(api_key, str) or not isinstance(api_secret, str) or not _KEY_NAME_RE.match(api_key):
            raise KeyRejected(COINBASE_KEY_FORMAT_MESSAGE) from None
        pem = api_secret.replace("\\n", "\n").strip().encode()
        try:
            key = load_pem_private_key(pem, password=None)
        except Exception:
            raise KeyRejected(COINBASE_KEY_FORMAT_MESSAGE) from None
        if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
            raise KeyRejected(COINBASE_KEY_FORMAT_MESSAGE) from None
        return key

    def _token(self, api_key: str, private_key: ec.EllipticCurvePrivateKey, host: str) -> str:
        now = int(time.time())
        claims = {
            "sub": api_key,
            "iss": "cdp",
            "nbf": now,
            "exp": now + 120,
            "uri": f"GET {host}{COINBASE_PERMISSIONS_PATH}",
        }
        return jwt.encode(claims, private_key, algorithm="ES256", headers={"kid": api_key, "nonce": secrets.token_hex(16)})

    async def check(self, api_key: str, api_secret: str) -> KeyPermissions:
        private_key = self._load_private_key(api_key, api_secret)
        host = re.sub(r"^https?://", "", self.base_url)
        try:
            token = self._token(api_key, private_key, host)
        except Exception:
            raise KeyRejected(COINBASE_CHECK_FAILED_MESSAGE) from None
        try:
            timeout = aiohttp.ClientTimeout(total=self.timeout_seconds)
            async with self.session_factory(timeout=timeout) as session:
                async with session.get(
                    f"{self.base_url}{COINBASE_PERMISSIONS_PATH}",
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                ) as response:
                    status = response.status
                    data = await response.json(content_type=None) if status == 200 else None
        except Exception:
            raise KeyCheckUnavailable(COINBASE_CHECK_FAILED_MESSAGE) from None
        if status in AUTH_REFUSED_STATUSES:
            raise KeyRejected(COINBASE_CHECK_FAILED_MESSAGE) from None
        if status != 200 or not isinstance(data, dict):
            raise KeyCheckUnavailable(COINBASE_CHECK_FAILED_MESSAGE) from None
        flags = {name: data.get(name) for name in ("can_view", "can_trade", "can_transfer")}
        if not all(isinstance(value, bool) for value in flags.values()):
            raise KeyCheckUnavailable(COINBASE_CHECK_FAILED_MESSAGE) from None
        return KeyPermissions(
            can_view=flags["can_view"],
            can_trade=flags["can_trade"],
            can_withdraw=flags["can_transfer"],
            raw=[name for name, value in flags.items() if value],
            ip_allowlist=None,
        )


KRAKEN_BAD_ENCODING_MESSAGE = "Kraken API secret must be base64 text"
KRAKEN_CHECK_FAILED_MESSAGE = "Kraken permission check failed"
KRAKEN_KEY_INFO_PATH = "/0/private/GetApiKeyInfo"
KRAKEN_WITHDRAW_PERMISSIONS = frozenset({"withdraw-funds", "add-withdraw-address", "update-withdraw-address"})
# Fail closed on spellings we have not seen: any permission naming a withdrawal or transfer counts as withdraw-capable.
KRAKEN_WITHDRAW_MARKERS = ("withdraw", "transfer")
# Kraken errors that are the exchange's fault, not the key's. Any other error code counts as the key's fault,
# and so does a list that mixes the two.
KRAKEN_TRANSIENT_ERRORS = frozenset(
    {"EAPI:Rate limit exceeded", "EGeneral:Temporary lockout", "EGeneral:Internal error", "EAPI:Invalid nonce"}
)
KRAKEN_TRANSIENT_PREFIXES = ("EService:",)


def kraken_errors_are_transient(errors: list) -> bool:
    return bool(errors) and all(
        isinstance(error, str) and (error in KRAKEN_TRANSIENT_ERRORS or error.startswith(KRAKEN_TRANSIENT_PREFIXES)) for error in errors
    )


def kraken_can_withdraw(permissions: list[str]) -> bool:
    return bool(KRAKEN_WITHDRAW_PERMISSIONS.intersection(permissions)) or any(
        marker in permission.lower() for permission in permissions for marker in KRAKEN_WITHDRAW_MARKERS
    )


def kraken_sign(url_path: str, nonce: str, postdata: str, secret_b64: str) -> str:
    digest = hashlib.sha256((nonce + postdata).encode()).digest()
    mac = hmac.new(base64.b64decode(secret_b64), url_path.encode() + digest, hashlib.sha512)
    return base64.b64encode(mac.digest()).decode()


class KrakenKeyChecker:
    def __init__(self, session_factory=aiohttp.ClientSession, base_url: str = "https://api.kraken.com", timeout_seconds: float = 10.0):
        self.session_factory = session_factory
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds

    async def check(self, api_key: str, api_secret: str) -> KeyPermissions:
        if not isinstance(api_key, str) or not api_key or not isinstance(api_secret, str) or not api_secret:
            raise KeyRejected(KRAKEN_BAD_ENCODING_MESSAGE) from None
        try:
            base64.b64decode(api_secret, validate=True)
        except (binascii.Error, ValueError):
            raise KeyRejected(KRAKEN_BAD_ENCODING_MESSAGE) from None
        nonce = str(time.time_ns() // 1_000_000)
        body = f"nonce={nonce}"
        try:
            signature = kraken_sign(KRAKEN_KEY_INFO_PATH, nonce, body, api_secret)
            timeout = aiohttp.ClientTimeout(total=self.timeout_seconds)
            async with self.session_factory(timeout=timeout) as session:
                async with session.post(
                    f"{self.base_url}{KRAKEN_KEY_INFO_PATH}",
                    data=body.encode(),
                    headers={
                        "API-Key": api_key,
                        "API-Sign": signature,
                        "Content-Type": "application/x-www-form-urlencoded",
                        "Accept": "application/json",
                    },
                    allow_redirects=False,
                ) as response:
                    status = response.status
                    data = await response.json(content_type=None) if status == 200 else None
        except Exception:
            raise KeyCheckUnavailable(KRAKEN_CHECK_FAILED_MESSAGE) from None
        if status in AUTH_REFUSED_STATUSES:
            raise KeyRejected(KRAKEN_CHECK_FAILED_MESSAGE) from None
        if status != 200 or not isinstance(data, dict) or not isinstance(data.get("error"), list):
            raise KeyCheckUnavailable(KRAKEN_CHECK_FAILED_MESSAGE) from None
        errors = data["error"]
        if errors:
            # The error text is never echoed: only which of the two faults it is.
            kind = KeyCheckUnavailable if kraken_errors_are_transient(errors) else KeyRejected
            raise kind(KRAKEN_CHECK_FAILED_MESSAGE) from None
        result = data.get("result")
        if not isinstance(result, dict):
            raise KeyCheckUnavailable(KRAKEN_CHECK_FAILED_MESSAGE) from None
        permissions, allowlist = result.get("permissions"), result.get("ip_allowlist")
        for items in (permissions, allowlist):
            if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
                raise KeyCheckUnavailable(KRAKEN_CHECK_FAILED_MESSAGE) from None
        return KeyPermissions(
            can_view="query-funds" in permissions,
            can_trade="modify-trades" in permissions,
            can_withdraw=kraken_can_withdraw(permissions),
            raw=list(permissions),
            ip_allowlist=list(allowlist),
        )
