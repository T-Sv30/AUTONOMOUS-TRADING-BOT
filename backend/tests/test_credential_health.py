"""M3 task 5: stored keys are re-checked with the three-tier policy, and a bad key stops only its owner's bot."""

import base64
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fakes import FakeDB

import services.credential_health_v2 as health_module
from scripts.generate_credential_keys import generate
from services.credential_health_v2 import (
    ADMIN_SUSPENDED_ALERT,
    MEMBER_SUSPENDED_ALERT,
    MEMBER_UNAVAILABLE_ALERT,
    RECHECK_INTERVAL_SECONDS,
    UNAVAILABLE_LIMIT,
    UNAVAILABLE_MIN_SPAN_SECONDS,
    CredentialHealthV2,
)
from services.credential_loader_v2 import CredentialLoaderV2, CredentialSuspended, NoActiveCredential
from services.credential_vault_v2 import CredentialOpener, CredentialSealer
from services.exchange_credential_service_v2 import ExchangeCredentialServiceV2
from services.exchange_key_permissions_v2 import CoinbaseAdvancedKeyChecker, KrakenKeyChecker
from services.mongo_indexes_v2 import MongoIndexServiceV2

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)

KRAKEN_KEYS = {
    "m1": ("kraken-key-of-m1-AAAA", base64.b64encode(b"m1-kraken-secret-bytes-0123456789").decode()),
    "m2": ("kraken-key-of-m2-BBBB", base64.b64encode(b"m2-kraken-secret-bytes-9876543210").decode()),
}
COINBASE_KEY = "organizations/6c1f0a52-7d3e-4b8a-9f21-0e5d4c3b2a19/apiKeys/b7e2d9f4-1a63-4c58-8d07-5f3a9e6c1b42"
COINBASE_PEM = (
    ec.generate_private_key(ec.SECP256R1())
    .private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption())
    .decode()
)
ALL_SECRET_TEXT = [COINBASE_KEY, COINBASE_PEM.split("\n")[1]] + [part for pair in KRAKEN_KEYS.values() for part in pair]


def fixture(name: str):
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture(scope="module")
def vault():
    pub, priv = generate()
    return CredentialSealer(base64.b64decode(pub)), CredentialOpener(base64.b64decode(priv))


class Response:
    def __init__(self, status, body, raises):
        self.status, self.body, self.raises = status, body, raises

    async def __aenter__(self):
        if self.raises:
            raise self.raises
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        return self.body


class Exchange:
    """A recorded exchange: answers each request from the queued replies, the last one repeating."""

    def __init__(self, *replies):
        self.replies = list(replies) or [{"body": None}]
        self.calls: list[dict] = []

    def _next(self):
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        return Response(reply.get("status", 200), reply.get("body"), reply.get("raises"))

    def factory(self, **kwargs):
        exchange = self

        class Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

            def post(self, url, data=None, headers=None, allow_redirects=True):
                exchange.calls.append({"url": url, "headers": headers})
                return exchange._next()

            def get(self, url, headers=None):
                exchange.calls.append({"url": url, "headers": headers})
                return exchange._next()

        return Session()


def credential(sealer, record_id, user_id, *, exchange="kraken", status="active", checked_at=None, **extra):
    if exchange == "kraken":
        api_key, api_secret = KRAKEN_KEYS[user_id]
    else:
        api_key, api_secret = COINBASE_KEY, COINBASE_PEM
    return {
        "id": record_id,
        "user_id": user_id,
        "exchange": exchange,
        "key_last4": api_key[-4:],
        "sealed": sealer.seal({"api_key": api_key, "api_secret": api_secret}),
        "permissions": {"can_view": True, "can_trade": True, "can_withdraw": False, "raw": [], "ip_allowlist": []},
        "status": status,
        "checked_at": checked_at or (NOW - timedelta(seconds=RECHECK_INTERVAL_SECONDS + 60)).isoformat(),
        "created_at": "2026-12-01T00:00:00+00:00",
        **extra,
    }


async def seeded(*records, bots=None):
    db = FakeDB()
    await db.users.insert_one({"id": "a1", "roles": ["admin"], "status": "active"})
    await db.users.insert_one({"id": "a2", "roles": ["admin", "member"], "status": "active"})
    await db.users.insert_one({"id": "a3", "roles": ["admin"], "status": "suspended"})
    await db.users.insert_one({"id": "m1", "roles": ["member"], "status": "active"})
    await db.users.insert_one({"id": "m2", "roles": ["member"], "status": "active"})
    for item in records:
        await db.exchange_credentials.insert_one(item)
    for bot in bots if bots is not None else [{"user_id": "m1", "is_active": True}, {"user_id": "m2", "is_active": True}]:
        await db.bot_configs.insert_one(bot)
    return db


def health(db, opener, kraken=None, coinbase=None):
    checkers = {
        "kraken": KrakenKeyChecker(session_factory=(kraken or Exchange()).factory),
        "coinbase_advanced": CoinbaseAdvancedKeyChecker(session_factory=(coinbase or Exchange()).factory),
    }
    return CredentialHealthV2(db, opener, checkers, None)


def stored(db, record_id):
    return next(doc for doc in db.exchange_credentials.docs if doc["id"] == record_id)


def bot(db, user_id):
    return next(doc for doc in db.bot_configs.docs if doc["user_id"] == user_id)


def alerts_for(db, user_id):
    return [alert for alert in db.alerts.docs if alert["user_id"] == user_id]


KRAKEN_OK = {"body": fixture("kraken_api_key_info_no_withdraw.json")}
KRAKEN_WITHDRAW = {"body": fixture("kraken_api_key_info_withdraw.json")}
KRAKEN_REVOKED = {"body": {"error": ["EAPI:Invalid key"]}}
KRAKEN_DOWN = {"status": 503, "body": None}


def assert_suspended(db, record_id, reason):
    record = stored(db, record_id)
    assert record["status"] == "suspended"
    assert record["suspended_reason"] == reason
    assert record["suspended_at"] == NOW.isoformat()


def assert_critical_to_member_and_admins(db, member):
    member_alerts = alerts_for(db, member)
    assert [(a["type"], a["severity"]) for a in member_alerts] == [(MEMBER_SUSPENDED_ALERT, "critical")]
    for admin in ("a1", "a2"):
        assert [(a["type"], a["severity"]) for a in alerts_for(db, admin)] == [(ADMIN_SUSPENDED_ALERT, "critical")]
        assert alerts_for(db, admin)[0]["context"]["member_id"] == member
    assert alerts_for(db, "a3") == []


# --- Policy table, row 1: the key gained withdraw or transfer rights -------------------------------------------


async def test_withdraw_rights_gained_suspends_and_stops_the_bot(vault):
    sealer, opener = vault
    db = await seeded(credential(sealer, "c1", "m1"), credential(sealer, "c2", "m2"))
    result = await health(db, opener, kraken=Exchange(KRAKEN_WITHDRAW)).check(stored(db, "c1"), NOW)

    assert result.outcome == "can_withdraw"
    assert_suspended(db, "c1", "can_withdraw")
    assert bot(db, "m1")["is_active"] is False
    assert bot(db, "m2")["is_active"] is True
    assert stored(db, "c2")["status"] == "active"
    assert_critical_to_member_and_admins(db, "m1")
    assert alerts_for(db, "m2") == []


async def test_coinbase_transfer_rights_suspend_as_can_withdraw(vault):
    sealer, opener = vault
    db = await seeded(credential(sealer, "c1", "m1", exchange="coinbase_advanced"))
    exchange = Exchange({"body": fixture("coinbase_key_permissions_transfer.json")})
    result = await health(db, opener, coinbase=exchange).check(stored(db, "c1"), NOW)
    assert result.outcome == "can_withdraw"
    assert_suspended(db, "c1", "can_withdraw")
    assert bot(db, "m1")["is_active"] is False


# --- Policy table, row 2: revoked or invalid, or lost trade rights ---------------------------------------------


@pytest.mark.parametrize("reply", [KRAKEN_REVOKED, {"body": {"error": ["EGeneral:Permission denied"]}}, {"status": 401, "body": {}}])
async def test_revoked_or_invalid_key_suspends_as_invalid(vault, reply):
    sealer, opener = vault
    db = await seeded(credential(sealer, "c1", "m1"), credential(sealer, "c2", "m2"))
    result = await health(db, opener, kraken=Exchange(reply)).check(stored(db, "c1"), NOW)
    assert result.outcome == "invalid"
    assert_suspended(db, "c1", "invalid")
    assert bot(db, "m1")["is_active"] is False
    assert bot(db, "m2")["is_active"] is True
    assert_critical_to_member_and_admins(db, "m1")


async def test_coinbase_revoked_key_suspends_as_invalid(vault):
    sealer, opener = vault
    db = await seeded(credential(sealer, "c1", "m1", exchange="coinbase_advanced"))
    result = await health(db, opener, coinbase=Exchange({"status": 401, "body": {}})).check(stored(db, "c1"), NOW)
    assert result.outcome == "invalid"
    assert_suspended(db, "c1", "invalid")


async def test_lost_trade_rights_suspends_as_no_trade(vault):
    sealer, opener = vault
    db = await seeded(credential(sealer, "c1", "m1", exchange="coinbase_advanced"), credential(sealer, "c2", "m2"))
    exchange = Exchange({"body": fixture("coinbase_key_permissions_view_only.json")})
    result = await health(db, opener, coinbase=exchange).check(stored(db, "c1"), NOW)
    assert result.outcome == "no_trade"
    assert_suspended(db, "c1", "no_trade")
    assert bot(db, "m1")["is_active"] is False
    assert bot(db, "m2")["is_active"] is True
    assert_critical_to_member_and_admins(db, "m1")


async def test_kraken_lost_trade_rights_suspends_as_no_trade(vault):
    sealer, opener = vault
    db = await seeded(credential(sealer, "c1", "m1"))
    body = {"error": [], "result": {"permissions": ["query-funds"], "ip_allowlist": []}}
    result = await health(db, opener, kraken=Exchange({"body": body})).check(stored(db, "c1"), NOW)
    assert result.outcome == "no_trade"
    assert_suspended(db, "c1", "no_trade")


# --- Policy table, row 3: exchange timeout, 5xx or rate limit --------------------------------------------------


@pytest.mark.parametrize(
    "reply",
    [{"raises": TimeoutError()}, KRAKEN_DOWN, {"status": 429, "body": {}}, {"body": {"error": ["EAPI:Rate limit exceeded"]}}],
)
async def test_exchange_unavailable_keeps_the_bot_running_and_warns_the_member(vault, reply):
    sealer, opener = vault
    db = await seeded(credential(sealer, "c1", "m1"))
    before = stored(db, "c1")["checked_at"]
    result = await health(db, opener, kraken=Exchange(reply)).check(stored(db, "c1"), NOW)

    assert result.outcome == "unavailable"
    record = stored(db, "c1")
    assert record["status"] == "active"
    assert record["check_failures"] == 1
    assert record["first_failure_at"] == NOW.isoformat()
    assert record["checked_at"] == before  # still due, so the next sweep tries again
    assert bot(db, "m1")["is_active"] is True
    assert [(a["type"], a["severity"]) for a in alerts_for(db, "m1")] == [(MEMBER_UNAVAILABLE_ALERT, "warning")]
    assert alerts_for(db, "a1") == []


async def test_three_unavailable_checks_over_an_hour_suspend_as_invalid(vault):
    sealer, opener = vault
    db = await seeded(credential(sealer, "c1", "m1"), credential(sealer, "c2", "m2"))
    service = health(db, opener, kraken=Exchange(KRAKEN_DOWN))
    times = [NOW, NOW + timedelta(minutes=30), NOW + timedelta(seconds=UNAVAILABLE_MIN_SPAN_SECONDS)]
    results = [await service.check(stored(db, "c1"), at) for at in times]

    assert [r.outcome for r in results] == ["unavailable", "unavailable", "invalid"]
    record = stored(db, "c1")
    assert record["status"] == "suspended" and record["suspended_reason"] == "invalid"
    assert record["suspended_at"] == times[-1].isoformat()
    assert record["check_failures"] == UNAVAILABLE_LIMIT
    assert bot(db, "m1")["is_active"] is False
    assert bot(db, "m2")["is_active"] is True
    assert stored(db, "c2")["status"] == "active"
    assert [a["severity"] for a in alerts_for(db, "a1")] == ["critical"]


async def test_three_unavailable_checks_within_ten_minutes_do_not(vault):
    sealer, opener = vault
    db = await seeded(credential(sealer, "c1", "m1"))
    service = health(db, opener, kraken=Exchange(KRAKEN_DOWN))
    for minutes in (0, 4, 9):
        result = await service.check(stored(db, "c1"), NOW + timedelta(minutes=minutes))
        assert result.outcome == "unavailable"
    record = stored(db, "c1")
    assert record["status"] == "active"
    assert record["check_failures"] == 3
    assert record["first_failure_at"] == NOW.isoformat()
    assert bot(db, "m1")["is_active"] is True
    assert alerts_for(db, "a1") == []

    # A fourth failure once the span reaches an hour does suspend.
    result = await service.check(stored(db, "c1"), NOW + timedelta(seconds=UNAVAILABLE_MIN_SPAN_SECONDS))
    assert result.outcome == "invalid"
    assert stored(db, "c1")["status"] == "suspended"


async def test_ok_check_resets_the_failure_count(vault):
    sealer, opener = vault
    db = await seeded(credential(sealer, "c1", "m1"))
    service = health(db, opener, kraken=Exchange(KRAKEN_DOWN, KRAKEN_DOWN, KRAKEN_OK, KRAKEN_DOWN))
    await service.check(stored(db, "c1"), NOW)
    await service.check(stored(db, "c1"), NOW + timedelta(minutes=30))
    ok = await service.check(stored(db, "c1"), NOW + timedelta(minutes=50))
    assert ok.outcome == "ok"
    record = stored(db, "c1")
    assert record["check_failures"] == 0
    assert "first_failure_at" not in record
    assert record["checked_at"] == (NOW + timedelta(minutes=50)).isoformat()

    # The count starts over: one more failure past the hour mark is failure 1, not 3.
    later = await service.check(stored(db, "c1"), NOW + timedelta(minutes=70))
    assert later.outcome == "unavailable"
    assert stored(db, "c1")["check_failures"] == 1
    assert stored(db, "c1")["status"] == "active"


async def test_ok_check_keeps_the_key_active_and_records_fresh_permissions(vault):
    sealer, opener = vault
    db = await seeded(credential(sealer, "c1", "m1"))
    exchange = Exchange(KRAKEN_OK)
    result = await health(db, opener, kraken=exchange).check(stored(db, "c1"), NOW)
    assert result.outcome == "ok"
    record = stored(db, "c1")
    assert record["status"] == "active"
    assert record["checked_at"] == NOW.isoformat()
    assert record["permissions"]["can_trade"] is True and record["permissions"]["can_withdraw"] is False
    assert bot(db, "m1")["is_active"] is True
    assert db.alerts.docs == []
    # The check used this record's own key.
    assert [call["headers"]["API-Key"] for call in exchange.calls] == [KRAKEN_KEYS["m1"][0]]


# --- Order-path auth errors ------------------------------------------------------------------------------------


async def test_auth_error_during_order_suspends_only_that_member(vault):
    sealer, opener = vault
    db = await seeded(
        credential(sealer, "c1", "m1"),
        credential(sealer, "c1cb", "m1", exchange="coinbase_advanced"),
        credential(sealer, "c2", "m2"),
        bots=[
            {"user_id": "m1", "exchange": "kraken", "is_active": True},
            {"user_id": "m1", "exchange": "coinbase_advanced", "is_active": True},
            {"user_id": "m2", "exchange": "kraken", "is_active": True},
        ],
    )
    exchange = Exchange(KRAKEN_OK)
    await health(db, opener, kraken=exchange).on_order_auth_error("m1", "kraken", NOW)

    assert exchange.calls == []  # the order error is the finding; nothing is asked of the exchange
    assert_suspended(db, "c1", "invalid")
    assert stored(db, "c1cb")["status"] == "active"
    assert stored(db, "c2")["status"] == "active"
    states = {(b["user_id"], b["exchange"]): b["is_active"] for b in db.bot_configs.docs}
    assert states == {("m1", "kraken"): False, ("m1", "coinbase_advanced"): True, ("m2", "kraken"): True}
    assert_critical_to_member_and_admins(db, "m1")
    assert alerts_for(db, "m2") == []
    checks = db.credential_checks.docs
    assert [(c["credential_id"], c["outcome"]) for c in checks] == [("c1", "invalid")]


async def test_auth_error_stops_every_bot_of_the_member_when_bots_carry_no_exchange(vault):
    sealer, opener = vault
    db = await seeded(credential(sealer, "c1", "m1"), credential(sealer, "c2", "m2"))
    await health(db, opener).on_order_auth_error("m1", "kraken", NOW)
    assert bot(db, "m1")["is_active"] is False
    assert bot(db, "m1")["halt_reason"] == "exchange_key_suspended"
    assert bot(db, "m2")["is_active"] is True


async def test_auth_error_without_an_active_key_still_stops_the_bot(vault):
    sealer, opener = vault
    db = await seeded(credential(sealer, "c1", "m1", status="suspended", suspended_reason="no_trade"))
    await health(db, opener).on_order_auth_error("m1", "kraken", NOW)
    assert bot(db, "m1")["is_active"] is False
    assert stored(db, "c1")["suspended_reason"] == "no_trade"
    assert bot(db, "m2")["is_active"] is True


# --- Secrets, reads and the never-reactivate rule --------------------------------------------------------------


async def test_check_record_contains_no_key_material(vault, caplog):
    sealer, opener = vault
    replies = [KRAKEN_OK, KRAKEN_DOWN, {"raises": TimeoutError(KRAKEN_KEYS["m1"][1])}, KRAKEN_WITHDRAW]
    db = await seeded(*(credential(sealer, f"c{i}", "m1" if i % 2 else "m2") for i in range(len(replies))))
    caplog.set_level(logging.DEBUG)
    for index, reply in enumerate(replies):
        await health(db, opener, kraken=Exchange(reply)).check(stored(db, f"c{index}"), NOW)
    cb = await seeded(credential(sealer, "cb", "m1", exchange="coinbase_advanced"))
    await health(cb, opener, coinbase=Exchange({"status": 401, "body": {"message": "key revoked: " + COINBASE_KEY}})).check(stored(cb, "cb"), NOW)
    await health(db, opener).on_order_auth_error("m1", "kraken", NOW)

    checks = db.credential_checks.docs + cb.credential_checks.docs
    assert len(checks) == len(replies) + 2
    for record in checks:
        assert {"credential_id", "outcome", "check_failures", "checked_at"} <= set(record)
        assert "sealed" not in record
    logs = " ".join(str(r.__dict__) for r in caplog.records)
    everything = json.dumps([checks, db.alerts.docs, cb.alerts.docs, db.bot_configs.docs], default=str) + logs
    for secret in ALL_SECRET_TEXT:
        assert secret not in everything
    assert "EAPI" not in everything and "key revoked" not in everything
    # The error is recorded by class name only.
    assert {c.get("error") for c in checks} >= {"KeyCheckUnavailable", "KeyRejected"}
    # Batch B gate I2(a): a suspended record keeps its sealed key (status alone keeps it from being opened).
    for record in db.exchange_credentials.docs + cb.exchange_credentials.docs:
        assert record["sealed"]["wrapped_key"]


async def test_suspended_credential_is_never_reactivated(vault):
    sealer, opener = vault
    db = await seeded(credential(sealer, "c1", "m1"))
    service = health(db, opener, kraken=Exchange(KRAKEN_REVOKED, KRAKEN_OK))
    assert (await service.check(stored(db, "c1"), NOW)).outcome == "invalid"
    snapshot = dict(stored(db, "c1"))
    with pytest.raises(NoActiveCredential):
        await service.check(snapshot, NOW + timedelta(hours=13))
    assert stored(db, "c1")["status"] == "suspended"
    assert await service.due(NOW + timedelta(days=2)) == []


class CountingOpener:
    """Wraps the worker's opener and counts every time a sealed key is opened."""

    def __init__(self, inner):
        self.inner = inner
        self.opened = 0

    def open(self, sealed):
        self.opened += 1
        return self.inner.open(sealed)


@pytest.mark.parametrize("reply", [KRAKEN_REVOKED, KRAKEN_WITHDRAW])
async def test_a_suspended_record_keeps_its_sealed_key_and_is_never_opened(vault, reply):
    """Batch B gate I2(a): suspension keeps the ciphertext, so a false suspension can be undone by an operator.
    Status "suspended" alone keeps the key from ever being opened again."""
    sealer, opener = vault
    db = await seeded(credential(sealer, "c1", "m1"))
    sealed_before = dict(stored(db, "c1")["sealed"])
    counting = CountingOpener(opener)
    service = health(db, counting, kraken=Exchange(reply, KRAKEN_OK))

    assert (await service.check(stored(db, "c1"), NOW)).suspended is True
    record = stored(db, "c1")
    assert record["status"] == "suspended"
    assert record["sealed"] == sealed_before
    assert counting.opened == 1  # the check itself

    # Nothing opens it after the suspension: not the next check, the due sweep, the order path or the loader.
    with pytest.raises(NoActiveCredential):
        await service.check(dict(record), NOW + timedelta(hours=13))
    assert await service.check_due(NOW + timedelta(days=2)) == []
    await service.on_order_auth_error("m1", "kraken", NOW + timedelta(days=2))
    with pytest.raises(CredentialSuspended):
        await CredentialLoaderV2(db, counting, adapter_factory=lambda *args: pytest.fail("adapter built")).adapter_for("m1", "kraken")
    assert counting.opened == 1
    assert stored(db, "c1")["status"] == "suspended"
    assert stored(db, "c1")["sealed"] == sealed_before


async def test_check_opens_only_an_active_record_of_the_named_owner(vault):
    sealer, opener = vault
    db = await seeded(credential(sealer, "c1", "m1"), credential(sealer, "c2", "m2"))
    exchange = Exchange(KRAKEN_OK)
    forged = {**stored(db, "c1"), "user_id": "m2"}  # a caller cannot point one member's record at another
    with pytest.raises(NoActiveCredential):
        await health(db, opener, kraken=exchange).check(forged, NOW)
    assert exchange.calls == []


async def test_due_returns_active_credentials_older_than_the_interval(vault):
    sealer, opener = vault
    fresh = (NOW - timedelta(seconds=RECHECK_INTERVAL_SECONDS - 60)).isoformat()
    db = await seeded(
        credential(sealer, "old", "m1"),
        credential(sealer, "fresh", "m2", checked_at=fresh),
        credential(sealer, "never", "m2", exchange="coinbase_advanced"),
        credential(sealer, "susp", "m1", exchange="coinbase_advanced", status="suspended"),
        credential(sealer, "repl", "m1", status="replaced"),
        credential(sealer, "pend", "m2", status="pending"),
    )
    stored(db, "never").pop("checked_at")
    due = await health(db, opener).due(NOW)
    assert sorted(item["id"] for item in due) == ["never", "old"]
    assert all("sealed" not in item for item in due)


async def test_due_reads_with_status_active_and_without_sealed(vault):
    sealer, opener = vault
    db = await seeded(credential(sealer, "old", "m1"))
    seen = []
    inner = db.exchange_credentials

    class Recording:
        def find(self, query=None, projection=None):
            seen.append((query, projection))
            return inner.find(query, projection)

    class RecordingDB:
        exchange_credentials = Recording()

    await CredentialHealthV2(RecordingDB(), opener, {}, None).due(NOW)
    assert seen and all(query["status"] == "active" and projection.get("sealed") == 0 for query, projection in seen)


async def test_member_list_shows_suspended_records(vault):
    sealer, opener = vault
    db = await seeded(credential(sealer, "c1", "m1"))
    await health(db, opener, kraken=Exchange(KRAKEN_WITHDRAW)).check(stored(db, "c1"), NOW)
    listed = await ExchangeCredentialServiceV2(db, None, {}).list("m1")
    assert [(item["id"], item["status"]) for item in listed] == [("c1", "suspended")]
    assert "sealed" not in listed[0]


def test_policy_constants():
    assert RECHECK_INTERVAL_SECONDS == 12 * 3600
    assert UNAVAILABLE_LIMIT == 3
    assert UNAVAILABLE_MIN_SPAN_SECONDS == 3600


def test_service_needs_an_opener():
    with pytest.raises(ValueError):
        CredentialHealthV2(FakeDB(), None, {}, None)


async def test_indexes_cover_credential_checks():
    db = FakeDB()
    result = await MongoIndexServiceV2(db).ensure_indexes()
    names = set(result["created_or_verified"])
    assert {
        "credential_checks_credential_checked",
        "credential_checks_user_checked",
        "credential_checks_exchange_checked",
        "exchange_credentials_status_checked",
    } <= names


# --- Batch B gate I2(b): the auth-finding breaker -------------------------------------------------------------

MEMBERS = ["m1", "m2", "m3", "m4", "m5"]
COINBASE_TRADE = {"body": fixture("coinbase_key_permissions_trade.json")}
COINBASE_401 = {"status": 401, "body": {"message": "Unauthorized: " + COINBASE_KEY}}


async def coinbase_members(sealer, members=MEMBERS):
    records = [credential(sealer, f"c-{member}", member, exchange="coinbase_advanced") for member in members]
    return await seeded(*records, bots=[{"user_id": member, "exchange": "coinbase_advanced", "is_active": True} for member in members])


def breaker_alerts(db, user_id):
    return [alert for alert in alerts_for(db, user_id) if alert["type"] == health_module.ADMIN_BREAKER_ALERT]


async def test_mass_auth_refusal_across_members_does_not_suspend_everyone(vault, caplog):
    """A worker clock two minutes slow, or a Coinbase-wide 401, refuses every key. Only the threshold is suspended;
    the rest are held as unavailable and every admin gets one critical alert."""
    sealer, opener = vault
    caplog.set_level(logging.DEBUG)
    db = await coinbase_members(sealer)
    service = health(db, opener, coinbase=Exchange(COINBASE_401))

    results = dict(await service.check_due(NOW))

    threshold = health_module.BREAKER_MIN_MEMBERS
    assert threshold == 3
    assert [results[f"c-{m}"] for m in MEMBERS] == ["invalid"] * threshold + ["unavailable"] * (len(MEMBERS) - threshold)
    for member in MEMBERS[:threshold]:
        assert_suspended(db, f"c-{member}", "invalid")
        assert bot(db, member)["is_active"] is False
    for member in MEMBERS[threshold:]:
        record = stored(db, f"c-{member}")
        assert record["status"] == "active" and record["check_failures"] == 1 and record["sealed"]
        assert bot(db, member)["is_active"] is True
        assert [a["type"] for a in alerts_for(db, member)] == [MEMBER_UNAVAILABLE_ALERT]
    held = [c for c in db.credential_checks.docs if c["outcome"] == "unavailable"]
    assert [(c["credential_id"], c["error"]) for c in held] == [(f"c-{m}", "KeyRejected") for m in MEMBERS[threshold:]]

    # One critical breaker alert per admin, naming the exchange and the count, never the suspended admin.
    for admin in ("a1", "a2"):
        [alert] = breaker_alerts(db, admin)
        assert alert["severity"] == "critical"
        assert alert["context"]["exchange"] == "coinbase_advanced"
        assert alert["context"]["suspended_members"] == threshold
        assert "coinbase_advanced" in alert["message"] and str(threshold) in alert["message"]
    assert alerts_for(db, "a3") == []

    # The next sweep inside the window holds them again; the admin alert is deduplicated, not repeated.
    later = dict(await service.check_due(NOW + timedelta(minutes=5)))
    assert later == {f"c-{m}": "unavailable" for m in MEMBERS[threshold:]}
    for admin in ("a1", "a2"):
        assert len(breaker_alerts(db, admin)) == 1
    assert [stored(db, f"c-{m}")["status"] for m in MEMBERS] == ["suspended"] * threshold + ["active"] * (len(MEMBERS) - threshold)

    everything = json.dumps([db.credential_checks.docs, db.alerts.docs], default=str) + " ".join(str(r.__dict__) for r in caplog.records)
    for secret in ALL_SECRET_TEXT:
        assert secret not in everything
    assert "Unauthorized" not in everything


async def test_a_single_members_401_still_suspends_at_once(vault):
    sealer, opener = vault
    db = await coinbase_members(sealer)
    fine = health(db, opener, coinbase=Exchange(COINBASE_TRADE))
    for member in MEMBERS[:4]:
        assert (await fine.check(stored(db, f"c-{member}"), NOW)).outcome == "ok"

    result = await health(db, opener, coinbase=Exchange(COINBASE_401)).check(stored(db, "c-m5"), NOW + timedelta(minutes=1))

    assert result.outcome == "invalid" and result.suspended is True
    record = stored(db, "c-m5")
    assert (record["status"], record["suspended_reason"]) == ("suspended", "invalid")
    assert bot(db, "m5")["is_active"] is False
    assert_critical_to_member_and_admins(db, "m5")
    assert breaker_alerts(db, "a1") == []


async def test_the_breaker_needs_half_of_the_checked_keys_refused(vault):
    """Three refusals among ten keys checked in the window is not a common-mode fault: a fourth refusal suspends."""
    sealer, opener = vault
    members = [f"m{i}" for i in range(1, 12)]
    db = await coinbase_members(sealer, members)
    fine = health(db, opener, coinbase=Exchange(COINBASE_TRADE))
    for member in members[:7]:
        assert (await fine.check(stored(db, f"c-{member}"), NOW)).outcome == "ok"
    refused = health(db, opener, coinbase=Exchange(COINBASE_401))
    outcomes = [(await refused.check(stored(db, f"c-{m}"), NOW + timedelta(minutes=1))).outcome for m in members[7:]]
    # The fourth refusal comes with 3 of 10 checked keys refused: under half, so it still suspends.
    assert outcomes == ["invalid"] * 4
    assert breaker_alerts(db, "a1") == []


async def test_refusals_older_than_the_window_do_not_count(vault):
    sealer, opener = vault
    db = await coinbase_members(sealer)
    service = health(db, opener, coinbase=Exchange(COINBASE_401))
    for member in MEMBERS[:3]:
        assert (await service.check(stored(db, f"c-{member}"), NOW)).outcome == "invalid"
    later = NOW + timedelta(seconds=health_module.BREAKER_WINDOW_SECONDS + 60)
    assert health_module.BREAKER_WINDOW_SECONDS == 600
    assert (await service.check(stored(db, "c-m4"), later)).outcome == "invalid"


async def test_can_withdraw_on_many_members_still_suspends_them_all(vault):
    sealer, opener = vault
    db = await coinbase_members(sealer)
    service = health(db, opener, coinbase=Exchange({"body": fixture("coinbase_key_permissions_transfer.json")}))
    results = dict(await service.check_due(NOW))
    assert results == {f"c-{m}": "can_withdraw" for m in MEMBERS}
    for member in MEMBERS:
        assert_suspended(db, f"c-{member}", "can_withdraw")
        assert bot(db, member)["is_active"] is False
    # And can_withdraw is never downgraded even after auth refusals tripped the breaker.
    more = await coinbase_members(sealer, ["m1", "m2", "m3", "m4"])
    await health(more, opener, coinbase=Exchange(COINBASE_401)).check_due(NOW)
    assert stored(more, "c-m4")["status"] == "active"
    more.exchange_credentials.docs.append(credential(sealer, "c-m5", "m5", exchange="coinbase_advanced"))
    more.bot_configs.docs.append({"user_id": "m5", "exchange": "coinbase_advanced", "is_active": True})
    transfer = health(more, opener, coinbase=Exchange({"body": fixture("coinbase_key_permissions_transfer.json")}))
    assert (await transfer.check(stored(more, "c-m5"), NOW + timedelta(minutes=1))).outcome == "can_withdraw"
    assert stored(more, "c-m5")["status"] == "suspended"
    assert bot(more, "m5")["is_active"] is False


async def test_the_breaker_also_holds_order_path_auth_errors(vault):
    sealer, opener = vault
    db = await coinbase_members(sealer)
    service = health(db, opener, coinbase=Exchange(COINBASE_401))
    for member in MEMBERS[:3]:
        await service.on_order_auth_error(member, "coinbase_advanced", NOW)
    assert [stored(db, f"c-{m}")["status"] for m in MEMBERS[:3]] == ["suspended"] * 3

    await service.on_order_auth_error("m4", "coinbase_advanced", NOW + timedelta(minutes=1))
    record = stored(db, "c-m4")
    assert record["status"] == "active" and record["check_failures"] == 1 and record["sealed"]
    last = db.credential_checks.docs[-1]
    assert (last["credential_id"], last["outcome"], last["source"], last["error"]) == ("c-m4", "unavailable", "order", "AdapterAuthError")
    assert len(breaker_alerts(db, "a1")) == 1

    # Another exchange is not affected by Coinbase's breaker.
    db.exchange_credentials.docs.append(credential(sealer, "k-m1", "m1"))
    await service.on_order_auth_error("m1", "kraken", NOW + timedelta(minutes=1))
    assert stored(db, "k-m1")["status"] == "suspended"


# --- Batch B gate re-review N1: held findings keep their auth-type identity in the share ------------------------

TWELVE = [f"m{i}" for i in range(1, 13)]


async def test_twelve_members_all_refused_suspend_exactly_the_threshold(vault):
    """Held keys count as refusals for the 50% share, so the breaker stays open for the rest of the sweep."""
    sealer, opener = vault
    db = await coinbase_members(sealer, TWELVE)
    service = health(db, opener, coinbase=Exchange(COINBASE_401))

    results = dict(await service.check_due(NOW))

    threshold = health_module.BREAKER_MIN_MEMBERS
    suspended = [m for m in TWELVE if stored(db, f"c-{m}")["status"] == "suspended"]
    assert suspended == TWELVE[:threshold]
    assert [results[f"c-{m}"] for m in TWELVE[threshold:]] == ["unavailable"] * (len(TWELVE) - threshold)
    held = [c for c in db.credential_checks.docs if c["outcome"] == "unavailable"]
    assert len(held) == len(TWELVE) - threshold
    assert all(c["held_finding"] == "invalid" for c in held)
    assert len(breaker_alerts(db, "a1")) == 1


async def test_a_second_window_with_the_same_members_suspends_at_most_the_threshold_more(vault):
    sealer, opener = vault
    db = await coinbase_members(sealer, TWELVE)
    service = health(db, opener, coinbase=Exchange(COINBASE_401))
    await service.check_due(NOW)
    first = sum(stored(db, f"c-{m}")["status"] == "suspended" for m in TWELVE)

    # A new window: the first sweep's suspensions and holds are older than BREAKER_WINDOW_SECONDS.
    await service.check_due(NOW + timedelta(seconds=health_module.BREAKER_WINDOW_SECONDS + 60))

    second = sum(stored(db, f"c-{m}")["status"] == "suspended" for m in TWELVE)
    assert first == health_module.BREAKER_MIN_MEMBERS
    assert second - first <= health_module.BREAKER_MIN_MEMBERS


async def test_ordinary_unavailable_checks_do_not_count_as_refusals(vault):
    """Only held auth findings join the share: a 5xx outage on other keys still dilutes it, as it should."""
    sealer, opener = vault
    db = await coinbase_members(sealer, TWELVE)
    down = health(db, opener, coinbase=Exchange({"status": 503, "body": None}))
    for member in TWELVE[:6]:
        assert (await down.check(stored(db, f"c-{member}"), NOW)).outcome == "unavailable"
    refused = health(db, opener, coinbase=Exchange(COINBASE_401))
    outcomes = [(await refused.check(stored(db, f"c-{m}"), NOW + timedelta(minutes=1))).outcome for m in TWELVE[6:10]]
    # 3 refused of 9 checked members is under half: the fourth refusal still suspends.
    assert outcomes == ["invalid"] * 4
    assert breaker_alerts(db, "a1") == []
