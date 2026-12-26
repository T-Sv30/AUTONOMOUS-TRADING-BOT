import json
from pathlib import Path
from urllib.parse import parse_qs

import pytest

import services.exchange_key_permissions_v2 as permissions_module
from services.exchange_key_permissions_v2 import (
    KRAKEN_WITHDRAW_PERMISSIONS,
    KeyCheckError,
    KeyPermissions,
    KrakenKeyChecker,
    kraken_sign,
)

FIXTURES = Path(__file__).parent / "fixtures"
SECRET = "kQH5HW/8p1uGOVjbgWA7FunAmGO8lsSUXNsu3eow76sz84Q18fWxnyRzBHCd3pd5nE9qa99HAZtuZuj6F1huXg=="
API_KEY = "4/SDrDBcOOPnm3nPlNfEMMJDeRcIVqPz+QhRxIodyZbI9po/aVRiHsgX"


def _fixture(name):
    return json.loads((FIXTURES / f"kraken_api_key_info_{name}.json").read_text())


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

        def post(self, url, data=None, headers=None, allow_redirects=True):
            calls.append({"url": url, "data": data, "headers": headers, "allow_redirects": allow_redirects})
            return FakeResponse(status, body, raises)

    return lambda **kwargs: Session()


async def run(body=None, status=200, raises=None, secret=SECRET):
    calls = []
    checker = KrakenKeyChecker(session_factory=make_factory(calls, status, body, raises))
    return await checker.check(API_KEY, secret), calls


def test_kraken_sign_matches_the_documented_example():
    postdata = "nonce=1616492376594&ordertype=limit&pair=XBTUSD&price=37500&type=buy&volume=1.25"
    signature = kraken_sign("/0/private/AddOrder", "1616492376594", postdata, SECRET)
    assert signature == "4/dpxb3iT4tp/ZCVEwSnEsLxx0bqyhLpdfOpc6fn7OR8+UClSV5n9E6aSS8MPtnRfp32bAb0nmbRn6H8ndwLUQ=="


async def test_withdraw_funds_permission_sets_can_withdraw():
    result, _ = await run(_fixture("withdraw"))
    assert result == KeyPermissions(
        True, True, True, ["query-funds", "withdraw-funds", "query-open-trades", "modify-trades"], []
    )


async def test_add_withdraw_address_alone_sets_can_withdraw():
    result, _ = await run(_fixture("address_only"))
    assert result.can_withdraw is True
    assert result.can_trade is False


@pytest.mark.parametrize("code", sorted(KRAKEN_WITHDRAW_PERMISSIONS))
async def test_every_withdraw_code_sets_can_withdraw(code):
    body = {"error": [], "result": {"permissions": [code], "ip_allowlist": []}}
    result, _ = await run(body)
    assert result.can_withdraw is True


@pytest.mark.parametrize("code", ["withdraw-crypto", "Transfer-Funds", "WITHDRAW", "earn-transfer"])
async def test_unknown_withdraw_or_transfer_permission_sets_can_withdraw(code):
    # Fail closed: a spelling Kraken may add later still counts as withdraw-capable.
    body = {"error": [], "result": {"permissions": ["query-funds", "modify-trades", code], "ip_allowlist": []}}
    result, _ = await run(body)
    assert result.can_withdraw is True


async def test_trade_and_query_permissions_map():
    result, _ = await run(_fixture("no_withdraw"))
    assert (result.can_view, result.can_trade, result.can_withdraw) == (True, True, False)
    assert result.raw == ["query-funds", "query-open-trades", "modify-trades"]
    assert result.ip_allowlist == ["203.0.113.7"]


async def test_view_only_and_empty_allowlist_stays_a_list():
    body = {"error": [], "result": {"permissions": ["query-funds"], "ip_allowlist": []}}
    result, _ = await run(body)
    assert (result.can_view, result.can_trade, result.can_withdraw) == (True, False, False)
    assert result.ip_allowlist == []


async def test_request_is_signed_form_encoded_and_does_not_follow_redirects():
    _, calls = await run(_fixture("no_withdraw"))
    assert len(calls) == 1
    call = calls[0]
    assert call["url"] == "https://api.kraken.com/0/private/GetApiKeyInfo"
    assert call["allow_redirects"] is False
    headers = call["headers"]
    assert headers["API-Key"] == API_KEY
    assert headers["Content-Type"] == "application/x-www-form-urlencoded"
    body = call["data"].decode()
    nonce = parse_qs(body)["nonce"][0]
    assert body == f"nonce={nonce}" and nonce.isdigit()
    assert headers["API-Sign"] == kraken_sign("/0/private/GetApiKeyInfo", nonce, body, SECRET)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"body": {"error": ["EAPI:Invalid key"], "result": {}}},
        {"body": {"error": ["EGeneral:Permission denied"]}},
        {"raises": TimeoutError()},
        {"status": 500, "body": {"error": []}},
        {"status": 302, "body": {}},
        {"body": ValueError(SECRET)},
        {"body": ["not", "a", "dict"]},
        {"body": {"error": []}},
        {"body": {"error": [], "result": "nope"}},
        {"body": {"error": [], "result": {"permissions": "query-funds", "ip_allowlist": []}}},
        {"body": {"error": [], "result": {"permissions": ["query-funds"]}}},
        {"body": {"error": [], "result": {"permissions": [1], "ip_allowlist": []}}},
    ],
)
async def test_kraken_error_array_raises_key_check_error(kwargs):
    with pytest.raises(KeyCheckError) as info:
        await run(**kwargs)
    text = str(info.value)
    assert SECRET not in text and API_KEY not in text
    assert info.value.__cause__ is None and info.value.__suppress_context__


@pytest.mark.parametrize("secret", ["not base64!", "abc", "", "kQH5 HW/8"])
async def test_invalid_base64_secret_is_refused_before_any_request(secret):
    calls = []
    checker = KrakenKeyChecker(session_factory=make_factory(calls, 200, _fixture("withdraw")))
    with pytest.raises(KeyCheckError) as info:
        await checker.check(API_KEY, secret)
    assert calls == []
    assert secret not in str(info.value) or secret == ""
    assert info.value.__cause__ is None


# M3 task 5: a failure is either the key's own fault (KeyRejected) or the exchange's (KeyCheckUnavailable).
# Both stay KeyCheckError subclasses, so M2's connect path is unchanged.

@pytest.mark.parametrize(
    "kwargs",
    [
        {"body": {"error": ["EAPI:Invalid key"], "result": {}}},
        {"body": {"error": ["EAPI:Invalid signature"]}},
        {"body": {"error": ["EGeneral:Permission denied"]}},
        {"body": {"error": ["EGeneral:Something new"]}},
        {"body": {"error": ["EService:Unavailable", "EAPI:Invalid key"]}},
        {"status": 401, "body": {}},
        {"status": 403, "body": {}},
    ],
)
async def test_kraken_key_fault_raises_key_rejected(kwargs):
    with pytest.raises(permissions_module.KeyRejected) as info:
        await run(**kwargs)
    assert isinstance(info.value, KeyCheckError)
    assert not isinstance(info.value, permissions_module.KeyCheckUnavailable)
    assert SECRET not in str(info.value) and API_KEY not in str(info.value)
    assert "EAPI" not in str(info.value) and "EGeneral" not in str(info.value)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"raises": TimeoutError()},
        {"status": 500, "body": {"error": []}},
        {"status": 502, "body": None},
        {"status": 429, "body": {}},
        {"body": {"error": ["EAPI:Rate limit exceeded"]}},
        {"body": {"error": ["EService:Unavailable"]}},
        {"body": {"error": ["EService:Busy"]}},
        {"body": {"error": ["EGeneral:Temporary lockout"]}},
        {"body": {"error": ["EGeneral:Internal error"]}},
        {"body": {"error": ["EAPI:Invalid nonce"]}},
        {"body": ValueError(SECRET)},
        {"body": ["not", "a", "dict"]},
        {"body": {"error": [], "result": "nope"}},
    ],
)
async def test_kraken_exchange_fault_raises_key_check_unavailable(kwargs):
    with pytest.raises(permissions_module.KeyCheckUnavailable) as info:
        await run(**kwargs)
    assert isinstance(info.value, KeyCheckError)
    assert not isinstance(info.value, permissions_module.KeyRejected)
    assert SECRET not in str(info.value) and API_KEY not in str(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__


async def test_kraken_bad_secret_encoding_is_rejected():
    checker = KrakenKeyChecker(session_factory=make_factory([], 200, _fixture("withdraw")))
    with pytest.raises(permissions_module.KeyRejected):
        await checker.check(API_KEY, "not base64!")
