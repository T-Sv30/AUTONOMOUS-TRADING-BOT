import json
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa

import services.exchange_key_permissions_v2 as permissions_module
from services.exchange_key_permissions_v2 import CoinbaseAdvancedKeyChecker, KeyCheckError, KeyPermissions

FIXTURES = Path(__file__).parent / "fixtures"
API_KEY = "organizations/6c1f0a52-7d3e-4b8a-9f21-0e5d4c3b2a19/apiKeys/b7e2d9f4-1a63-4c58-8d07-5f3a9e6c1b42"


def _fixture(name):
    return json.loads((FIXTURES / f"coinbase_key_permissions_{name}.json").read_text())


def _pem(key):
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
    ).decode()


EC_KEY = ec.generate_private_key(ec.SECP256R1())
EC_PEM = _pem(EC_KEY)


class FakeResponse:
    def __init__(self, status, body, raises):
        self.status, self.body, self.raises = status, body, raises

    async def __aenter__(self):
        if self.raises:
            raise self.raises
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        if isinstance(self.body, Exception):
            raise self.body
        return self.body


def make_factory(calls, status=200, body=None, raises=None):
    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        def get(self, url, headers=None):
            calls.append({"method": "GET", "url": url, "headers": headers})
            return FakeResponse(status, body, raises)

    return lambda **kwargs: Session()


async def run(body=None, status=200, raises=None, secret=EC_PEM, key=API_KEY):
    calls = []
    checker = CoinbaseAdvancedKeyChecker(session_factory=make_factory(calls, status, body, raises))
    result = await checker.check(key, secret)
    return result, calls


async def test_transfer_key_reports_can_withdraw():
    result, _ = await run(_fixture("transfer"))
    assert result == KeyPermissions(True, True, True, ["can_view", "can_trade", "can_transfer"], None)


async def test_view_only_key_reports_no_trade():
    result, _ = await run(_fixture("view_only"))
    assert (result.can_view, result.can_trade, result.can_withdraw) == (True, False, False)
    assert result.raw == ["can_view"]
    assert result.ip_allowlist is None


async def test_trade_key_reports_trade_without_withdraw():
    result, _ = await run(_fixture("trade"))
    assert (result.can_trade, result.can_withdraw) == (True, False)
    assert result.raw == ["can_view", "can_trade"]


async def test_request_is_signed_es256_for_the_permissions_uri():
    _, calls = await run(_fixture("view_only"), secret=EC_PEM.replace("\n", "\\n"))
    assert len(calls) == 1
    call = calls[0]
    assert call["method"] == "GET"
    assert call["url"] == "https://api.coinbase.com/api/v3/brokerage/key_permissions"
    scheme, token = call["headers"]["Authorization"].split(" ", 1)
    assert scheme == "Bearer"
    header = jwt.get_unverified_header(token)
    assert header["alg"] == "ES256" and header["kid"] == API_KEY
    assert len(header["nonce"]) == 32
    claims = jwt.decode(token, EC_KEY.public_key(), algorithms=["ES256"])
    assert claims["uri"] == "GET api.coinbase.com/api/v3/brokerage/key_permissions"
    assert claims["iss"] == "cdp" and claims["sub"] == API_KEY
    assert claims["exp"] - claims["nbf"] == 120


@pytest.mark.parametrize(
    "kwargs",
    [
        {"raises": TimeoutError()},
        {"status": 500, "body": {"message": "boom"}},
        {"status": 401, "body": {}},
        {"body": ValueError(EC_PEM)},
        {"body": ["not", "a", "dict"]},
        {"body": {"can_view": True, "can_trade": True}},
        {"body": {"can_view": True, "can_trade": "yes", "can_transfer": False}},
    ],
)
async def test_failures_raise_key_check_error_without_secret(kwargs):
    with pytest.raises(KeyCheckError) as info:
        await run(**kwargs)
    text = str(info.value)
    body = EC_PEM.split("\n")[1]
    assert body not in text and "PRIVATE KEY" not in text and "eyJ" not in text
    assert info.value.__cause__ is None and info.value.__suppress_context__


async def test_non_ec_secret_is_refused_before_any_request():
    rsa_pem = _pem(rsa.generate_private_key(65537, 2048))
    p384_pem = _pem(ec.generate_private_key(ec.SECP384R1()))
    for secret in (rsa_pem, p384_pem, "not a pem"):
        calls = []
        checker = CoinbaseAdvancedKeyChecker(session_factory=make_factory(calls, 200, _fixture("trade")))
        with pytest.raises(KeyCheckError, match="CDP key name with an EC private key") as info:
            await checker.check(API_KEY, secret)
        assert calls == []
        assert info.value.__cause__ is None


async def test_bad_key_name_is_refused_before_any_request():
    calls = []
    checker = CoinbaseAdvancedKeyChecker(session_factory=make_factory(calls, 200, _fixture("trade")))
    with pytest.raises(KeyCheckError, match="CDP key name"):
        await checker.check("plain-api-key", EC_PEM)
    assert calls == []


# M3 task 5: a failure is either the key's own fault (KeyRejected) or the exchange's (KeyCheckUnavailable).
# Both stay KeyCheckError subclasses, so M2's connect path is unchanged.

@pytest.mark.parametrize("status", [401, 403])
async def test_coinbase_auth_refusal_raises_key_rejected(status):
    with pytest.raises(permissions_module.KeyRejected) as info:
        await run({"message": "Unauthorized"}, status=status)
    assert isinstance(info.value, KeyCheckError)
    assert not isinstance(info.value, permissions_module.KeyCheckUnavailable)
    assert "Unauthorized" not in str(info.value)


async def test_coinbase_bad_key_format_raises_key_rejected():
    with pytest.raises(permissions_module.KeyRejected):
        await run(_fixture("trade"), key="plain-api-key")
    with pytest.raises(permissions_module.KeyRejected):
        await run(_fixture("trade"), secret="not a pem")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"raises": TimeoutError()},
        {"status": 500, "body": {"message": "boom"}},
        {"status": 503, "body": None},
        {"status": 429, "body": {"message": "rate limited"}},
        {"body": ValueError(EC_PEM)},
        {"body": ["not", "a", "dict"]},
        {"body": {"can_view": True, "can_trade": True}},
    ],
)
async def test_coinbase_exchange_fault_raises_key_check_unavailable(kwargs):
    with pytest.raises(permissions_module.KeyCheckUnavailable) as info:
        await run(**kwargs)
    assert isinstance(info.value, KeyCheckError)
    assert not isinstance(info.value, permissions_module.KeyRejected)
    assert "PRIVATE KEY" not in str(info.value) and "boom" not in str(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__
