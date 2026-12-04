"""M3 task 6: the worker starts one bot per member with that member's own adapter, and refuses to drop bots past 100."""

import asyncio
import base64
import json
import logging
import time
from datetime import UTC, datetime, timedelta

import pytest
from fakes import FakeDB

import services.bot_manager as bot_manager_module
import services.ccxt_adapter_v2 as ccxt_module
from scripts.generate_credential_keys import generate
from services.bot_engine import BotEngine
from services.bot_manager import BotManager
from services.credential_health_v2 import RECHECK_INTERVAL_SECONDS, CredentialHealthV2
from services.credential_loader_v2 import CredentialLoaderV2
from services.credential_vault_v2 import CredentialOpener, CredentialSealer
from services.exchange_key_permissions_v2 import KeyPermissions
from services.market_data_service import MarketDataService
from services.paper_execution_adapter_v2 import PaperExecutionAdapterV2

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
MAX_ACTIVE_BOTS = getattr(bot_manager_module, "MAX_ACTIVE_BOTS", 100)

KEYS = {
    "m1": ("kraken-key-of-m1-AAAA", "m1-secret-0123456789"),
    "m2": ("kraken-key-of-m2-BBBB", "m2-secret-9876543210"),
    "m3": ("kraken-key-of-m3-CCCC", "m3-secret-5555555555"),
    "m4": ("kraken-key-of-m4-DDDD", "m4-secret-4444444444"),
}
ALL_SECRET_TEXT = [part for pair in KEYS.values() for part in pair]
LEAKY_TEXT = "exchange said: invalid key kraken-key-of-m4-DDDD"

OK = KeyPermissions(can_view=True, can_trade=True, can_withdraw=False, raw=["trade"])
WITHDRAW = KeyPermissions(can_view=True, can_trade=True, can_withdraw=True, raw=["trade", "withdraw"])


@pytest.fixture(scope="module")
def vault():
    pub, priv = generate()
    return CredentialSealer(base64.b64decode(pub)), CredentialOpener(base64.b64decode(priv))


class RecordingChecker:
    """A fake exchange permission checker: answers per api key and records which key it was asked about."""

    def __init__(self, answers=None):
        self.answers = answers or {}
        self.seen: list[str] = []

    async def check(self, api_key, api_secret):
        self.seen.append(api_key)
        answer = self.answers.get(api_key, OK)
        if isinstance(answer, Exception):
            raise answer
        return answer


class RecordingHeartbeat:
    def __init__(self, on_beat=None):
        self.on_beat = on_beat
        self.acquired: list[str] = []
        self.released: list[str] = []
        self.renewals: list[tuple[float, list[str]]] = []
        self.beats: list[float] = []
        self.statuses: list[str] = []
        self.fail_error_beat = False
        self.fail_teardown = False  # mark_lifecycle, mark_stopped and the release calls raise, as with Mongo down
        self.lifecycle: list[str] = []
        self.release_all_calls = 0

    async def beat(self, *args, **kwargs):
        self.beats.append(time.monotonic())
        self.statuses.append(kwargs.get("status"))
        if self.fail_error_beat and kwargs.get("status") == "error":
            raise RuntimeError("mongo is down")
        if self.on_beat:
            self.on_beat()
        return True

    async def renew_active_ownerships(self, user_ids, ttl_seconds=None):
        self.renewals.append((time.monotonic(), sorted(user_ids)))
        return {"renewed": len(user_ids)}

    async def acquire_bot_ownership(self, user_id):
        self.acquired.append(user_id)
        return True

    def _teardown_call(self):
        if self.fail_teardown:
            raise RuntimeError("mongo is down")

    async def release_bot_ownership(self, user_id):
        self._teardown_call()
        self.released.append(user_id)
        return True

    async def release_all_owned_bots(self):
        self.release_all_calls += 1
        self._teardown_call()
        return 0

    async def mark_lifecycle(self, *, role, status, active_bots=None, metadata=None):
        if status != "starting":
            self._teardown_call()
        self.lifecycle.append(status)
        return {}

    async def mark_stopped(self, *, role, metadata=None):
        self._teardown_call()
        self.lifecycle.append("stopped")
        return {}

    def __getattr__(self, name):
        async def call(*args, **kwargs):
            return True

        return call


class IdleEngine(BotEngine):
    """A real BotEngine whose loop only waits, so a test can inspect what start_bot built."""

    async def start(self, user_id):
        await asyncio.Event().wait()


def credential(sealer, record_id, user_id, *, sealed=None, exchange="kraken"):
    api_key, api_secret = KEYS[user_id]
    return {
        "id": record_id,
        "user_id": user_id,
        "exchange": exchange,
        "key_last4": api_key[-4:],
        "sealed": sealed if sealed is not None else sealer.seal({"api_key": api_key, "api_secret": api_secret}),
        "status": "active",
        "checked_at": (NOW - timedelta(seconds=RECHECK_INTERVAL_SECONDS + 60)).isoformat(),
        "created_at": "2026-12-01T00:00:00+00:00",
    }


async def seeded(*records, members=("m1", "m2", "m3"), bots=None):
    db = FakeDB()
    await db.users.insert_one({"id": "a1", "roles": ["admin"], "status": "active"})
    await db.users.insert_one({"id": "a2", "roles": ["admin"], "status": "suspended"})
    for member in members:
        await db.users.insert_one({"id": member, "roles": ["member"], "status": "active"})
    for record in records:
        await db.exchange_credentials.insert_one(record)
    for bot in bots if bots is not None else [{"user_id": member, "is_active": True} for member in members]:
        await db.bot_configs.insert_one(bot)
    return db


def manager_for(db, opener, checker, heartbeat=None):
    market = MarketDataService(db=db, source="simulated", clock=lambda: NOW)
    health = CredentialHealthV2(db, opener, {"kraken": checker}, None)
    return BotManager(db, heartbeat=heartbeat or RecordingHeartbeat(), market=market, health=health, engine_factory=IdleEngine, clock=lambda: NOW), market


async def shutdown(manager):
    for task in manager.active_bots.values():
        task.cancel()
    await asyncio.gather(*manager.active_bots.values(), return_exceptions=True)


def alerts_for(db, user_id):
    return [alert for alert in db.alerts.docs if alert["user_id"] == user_id]


def no_secret_or_exception_text(db, caplog):
    logs = " ".join(str(record.__dict__) for record in caplog.records)
    everything = json.dumps([db.alerts.docs, db.bot_configs.docs, db.credential_checks.docs], default=str) + logs
    for secret in ALL_SECRET_TEXT:
        assert secret not in everything
    assert "exchange said" not in everything


async def test_101_active_configs_is_a_critical_alert_not_a_silent_drop(caplog):
    caplog.set_level(logging.DEBUG)
    count = MAX_ACTIVE_BOTS + 1
    members = [f"u{index:03d}" for index in range(count)]
    db = await seeded(members=members)
    manager = BotManager(db, heartbeat=None)
    manager.heartbeat = RecordingHeartbeat(on_beat=lambda: setattr(manager, "running", False))
    manager.POLL_SECONDS = 0.01

    started: list[str] = []
    stopped: list[tuple[str, str]] = []

    async def record_start(user_id):
        started.append(user_id)

    async def record_stop(user_id, reason="operator_stop"):
        stopped.append((user_id, reason))

    manager.start_bot = record_start
    manager.stop_bot = record_stop
    # One bot already runs; it keeps running while the cap is exceeded.
    running = asyncio.create_task(asyncio.Event().wait())
    manager.active_bots["u000"] = running

    for _ in range(2):  # two cycles: the admin alert is deduplicated, not repeated
        await asyncio.wait_for(manager.start_manager(), timeout=10)
        manager.stopping = False

    assert started == []
    assert manager.heartbeat.acquired == []
    assert not running.done()
    assert [entry for entry in stopped if entry[1] != "manager_shutdown"] == []

    critical = [record for record in caplog.records if record.getMessage() == "bot_capacity_exceeded"]
    assert critical and all(record.levelno == logging.CRITICAL for record in critical)
    assert critical[0].extra_fields["active_configs"] == count

    admin_alerts = alerts_for(db, "a1")
    assert len(admin_alerts) == 1
    alert = admin_alerts[0]
    assert alert["type"] == "bot_capacity_exceeded"
    assert alert["severity"] == "critical"
    assert alert["count"] == 2  # the second cycle refreshed the open alert inside the hour
    assert alert["context"]["active_configs"] == count
    assert alert["context"]["max_active_bots"] == MAX_ACTIVE_BOTS
    assert str(count) in alert["message"]
    assert alerts_for(db, "a2") == []  # a suspended admin is not told
    running.cancel()


async def test_each_member_gets_an_adapter_from_their_own_key(vault, monkeypatch):
    """Ruling R-6A: every M3 bot is paper, so "an adapter from their own key" reads as follows.

    Each member's engine gets its own PaperExecutionAdapterV2, never shared, fed by the one shared market.
    Each member's own key, and only that key, is health-checked before their start. No key-backed adapter is
    reachable from start_bot: the only builder of one is CredentialLoaderV2.adapter_for(member), which reads
    that member's key alone, and start_bot never calls it.
    """
    sealer, opener = vault
    db = await seeded(credential(sealer, "c1", "m1"), credential(sealer, "c2", "m2"))  # m3 has no key: paper only

    def no_key_backed_adapter(*args, **kwargs):
        raise AssertionError("start_bot must not build a key-backed adapter in M3")

    monkeypatch.setattr(ccxt_module.CcxtAdapterV2, "__init__", no_key_backed_adapter)
    monkeypatch.setattr(CredentialLoaderV2, "adapter_for", no_key_backed_adapter)

    checker = RecordingChecker()
    manager, market = manager_for(db, opener, checker)
    for member in ("m1", "m2", "m3"):
        await manager.start_bot(member)
    try:
        assert set(manager.active_bots) == {"m1", "m2", "m3"}
        adapters = {member: manager.bot_engines[member].adapter for member in ("m1", "m2", "m3")}
        assert all(type(adapter) is PaperExecutionAdapterV2 for adapter in adapters.values())
        assert len({id(adapter) for adapter in adapters.values()}) == 3  # one instance per member
        for member, adapter in adapters.items():
            engine = manager.bot_engines[member]
            assert adapter.market_data is market  # fed by the shared market data
            assert engine.execution.trading_service.adapter is adapter  # orders go through this member's adapter
            assert manager.active_bots[member].get_name() == f"paper-bot-{member}"  # the task runs this member's bot
        # Each member's own key was checked once, before their start; m3 had none to check.
        assert checker.seen == [KEYS["m1"][0], KEYS["m2"][0]]
        assert {check["user_id"]: check["outcome"] for check in db.credential_checks.docs} == {"m1": "ok", "m2": "ok"}
        assert db.alerts.docs == []
    finally:
        await shutdown(manager)

    # The bot manager module does not even import a key-backed adapter builder.
    assert not hasattr(bot_manager_module, "CcxtAdapterV2")
    assert not hasattr(bot_manager_module, "CredentialLoaderV2")


async def test_a_member_engine_reads_prices_through_its_adapter():
    db = FakeDB()
    market = MarketDataService(db=db, source="simulated", clock=lambda: NOW)
    adapter = PaperExecutionAdapterV2(market_data=market)
    engine = BotEngine(db, market=market, adapter=adapter, owns_market=False)
    asked: list[str] = []
    real_fetch_ticker = adapter.fetch_ticker

    async def spy(symbol):
        asked.append(symbol)
        return await real_fetch_ticker(symbol)

    adapter.fetch_ticker = spy
    price_map = await engine.get_price_map("u1", ["BTC-USD"])
    assert asked == ["BTC-USD"]
    assert price_map["BTC-USD"] == (await market.get_current_price("BTC-USD"))["price"]


async def test_a_bot_engine_refuses_a_key_backed_adapter():
    class KeyBacked:
        market_data = None

    with pytest.raises(TypeError, match="paper adapter only"):
        BotEngine(FakeDB(), adapter=KeyBacked())


async def test_failed_health_check_blocks_only_that_members_start(vault, caplog):
    caplog.set_level(logging.DEBUG)
    sealer, opener = vault
    members = ("m1", "m2", "m3", "m4", "m5", "m6")
    db = await seeded(
        credential(sealer, "c1", "m1"),  # gained withdraw rights: suspended, start blocked
        credential(sealer, "c2", "m2"),  # ok: starts
        credential(sealer, "c3", "m3", sealed={"v": 1, "token": "not-a-real-seal"}),  # vault error: start blocked
        credential(sealer, "c4", "m4"),  # exchange unreachable: unavailable does not block a paper start
        members=members,
        bots=[
            *({"user_id": member, "is_active": True} for member in ("m1", "m2", "m3", "m4", "m6")),
            {"user_id": "m5", "is_active": True, "execution_mode": "live"},  # asks for more than paper: refused
        ],
    )
    checker = RecordingChecker({KEYS["m1"][0]: WITHDRAW, KEYS["m4"][0]: TimeoutError(LEAKY_TEXT)})
    heartbeat = RecordingHeartbeat()
    manager, _ = manager_for(db, opener, checker, heartbeat=heartbeat)

    real_check = manager.health.check

    async def explode(credential, now):  # only m6's check raises; everyone else's runs for real
        if credential["user_id"] == "m6":
            raise RuntimeError(LEAKY_TEXT)
        return await real_check(credential, now)

    try:
        for member in members:
            await manager.start_bot(member)
        assert set(manager.active_bots) == {"m2", "m4", "m6"}  # m6 has no key, so no check runs for it

        # m6 again, now with a key whose check raises: blocked, by class name only.
        await shutdown(manager)
        manager.active_bots.clear()
        manager.bot_engines.clear()
        await db.exchange_credentials.insert_one(credential(sealer, "c6", "m4") | {"id": "c6", "user_id": "m6"})
        manager.health.check = explode
        await manager.start_bot("m6")
        await manager.start_bot("m2")
        assert set(manager.active_bots) == {"m2"}  # only m6 was blocked; m2's start is unaffected

        blocked = {alert["user_id"]: alert for alert in db.alerts.docs if alert["type"] == "bot_start_blocked"}
        assert set(blocked) == {"m1", "m3", "m5", "m6"}
        assert blocked["m1"]["context"]["reason"] == "can_withdraw"
        assert blocked["m3"]["context"]["reason"] == "CredentialVaultError"
        assert blocked["m5"]["context"]["reason"] == "not_paper"
        assert blocked["m6"]["context"]["reason"] == "RuntimeError"
        assert all(alert["severity"] == "critical" for alert in blocked.values())
        # The admin gets one alert per blocked member; one member's alert never absorbs another's.
        admin_blocked = [alert for alert in alerts_for(db, "a1") if alert["type"] == "member_bot_start_blocked"]
        assert sorted(alert["context"]["member_id"] for alert in admin_blocked) == ["m1", "m3", "m5", "m6"]
        assert alerts_for(db, "a2") == []
        # A blocked member's ownership is released, so nothing holds it.
        assert {"m1", "m3", "m5", "m6"} <= set(heartbeat.released)
        assert "m2" not in heartbeat.released
        # The suspension touched only m1.
        assert next(doc for doc in db.exchange_credentials.docs if doc["id"] == "c1")["status"] == "suspended"
        assert all(doc["status"] == "active" for doc in db.exchange_credentials.docs if doc["id"] != "c1")
        no_secret_or_exception_text(db, caplog)
    finally:
        await shutdown(manager)


async def test_a_blocked_start_is_not_retried_every_poll(vault):
    sealer, opener = vault
    db = await seeded(credential(sealer, "c3", "m3", sealed={"v": 1, "token": "not-a-real-seal"}), members=("m3",))
    clock = {"now": NOW}
    manager, _ = manager_for(db, opener, RecordingChecker())
    manager.clock = lambda: clock["now"]
    real_check = manager.health.check
    checks: list[str] = []

    async def counting_check(credential, now):
        checks.append(credential["id"])
        return await real_check(credential, now)

    manager.health.check = counting_check
    await manager.start_bot("m3")
    await manager.start_bot("m3")
    assert checks == ["c3"]  # the second poll inside the back-off does not check again
    assert manager.start_blocked("m3")
    clock["now"] = NOW + timedelta(seconds=bot_manager_module.START_RETRY_SECONDS + 1)
    assert not manager.start_blocked("m3")
    await manager.start_bot("m3")
    assert checks == ["c3", "c3"]
    blocked = [alert for alert in db.alerts.docs if alert["type"] == "bot_start_blocked"]
    assert len(blocked) == 1  # deduplicated for an hour
    assert manager.active_bots == {}
    await shutdown(manager)


async def test_due_sweep_checks_oldest_first_and_one_failure_does_not_stop_it(vault):
    sealer, opener = vault
    newest = credential(sealer, "c1", "m1") | {"checked_at": (NOW - timedelta(seconds=RECHECK_INTERVAL_SECONDS + 60)).isoformat()}
    broken = credential(sealer, "c2", "m2", sealed={"v": 1, "token": "not-a-real-seal"}) | {
        "checked_at": (NOW - timedelta(days=2)).isoformat()
    }
    oldest = credential(sealer, "c3", "m3") | {"checked_at": (NOW - timedelta(days=3)).isoformat()}
    never = credential(sealer, "c4", "m4")
    never.pop("checked_at")
    db = await seeded(newest, broken, oldest, never, members=("m1", "m2", "m3", "m4"))
    checker = RecordingChecker()
    health = CredentialHealthV2(db, opener, {"kraken": checker}, None)

    due = await health.due(NOW)
    assert [record["id"] for record in due] == ["c4", "c3", "c2", "c1"]  # never checked first, then oldest checked

    results = await health.check_due(NOW)
    assert results == [("c4", "ok"), ("c3", "ok"), ("c2", "CredentialVaultError"), ("c1", "ok")]
    assert checker.seen == [KEYS["m4"][0], KEYS["m3"][0], KEYS["m1"][0]]


class SlowChecker(RecordingChecker):
    """Answers ok after a delay, like a slow exchange; records when each key's check ran."""

    def __init__(self, delay):
        super().__init__()
        self.delay = delay
        self.windows: dict[str, tuple[float, float]] = {}

    async def check(self, api_key, api_secret):
        started = time.monotonic()
        await asyncio.sleep(self.delay)
        self.windows[api_key] = (started, time.monotonic())
        return await super().check(api_key, api_secret)


async def run_manager_until(manager, condition, limit_seconds=10) -> set[str]:
    """Run the manager loop until condition() holds; return the running bots at that moment (shutdown stops them all)."""
    task = asyncio.create_task(manager.start_manager())
    try:
        deadline = time.monotonic() + limit_seconds
        while not condition():
            assert time.monotonic() < deadline, "condition not reached"
            assert not task.done(), "the manager loop ended early"
            await asyncio.sleep(0.01)
        return set(manager.active_bots)
    finally:
        manager.running = False
        await asyncio.wait_for(task, timeout=limit_seconds)


async def test_slow_key_checks_never_let_running_bots_leases_or_the_heartbeat_lapse(vault):
    """Review I1: a start's live key check must not hold up ownership renewal or the heartbeat for other bots."""
    sealer, opener = vault
    db = await seeded(credential(sealer, "c2", "m2"), credential(sealer, "c3", "m3"))  # m1 has no key and starts at once
    checker = SlowChecker(delay=0.5)
    heartbeat = RecordingHeartbeat()
    manager, _ = manager_for(db, opener, checker, heartbeat=heartbeat)
    manager.POLL_SECONDS = 0.01
    manager.KEEPALIVE_SECONDS = 0.05

    await run_manager_until(manager, lambda: {"m1", "m2", "m3"} <= set(manager.active_bots))

    for member, also_held in (("m2", {"m1", "m2"}), ("m3", {"m1", "m2", "m3"})):
        started, ended = checker.windows[KEYS[member][0]]
        renewed = [ids for at, ids in heartbeat.renewals if started <= at <= ended]
        # Renewed several times while this member's key was being checked, covering every held ownership.
        assert len(renewed) >= 3, (member, renewed)
        assert all(also_held <= set(ids) for ids in renewed), (member, renewed)
        assert len([at for at in heartbeat.beats if started <= at <= ended]) >= 3


async def test_a_failure_while_refusing_or_building_one_start_never_stops_another(vault, caplog):
    """Review M1 / carry-over 1: a broken alert path or a failing engine build stops only that member, and frees its ownership."""
    caplog.set_level(logging.DEBUG)
    sealer, opener = vault
    db = await seeded(
        bots=[
            {"user_id": "m1", "is_active": True, "execution_mode": "live"},  # refused; the alert itself then fails
            {"user_id": "m2", "is_active": True},  # its engine fails to build
            {"user_id": "m3", "is_active": True},  # starts in the same cycle
        ]
    )
    heartbeat = RecordingHeartbeat()
    manager, _ = manager_for(db, opener, RecordingChecker(), heartbeat=heartbeat)
    manager.POLL_SECONDS = 0.01

    class BrokenAlerts:
        async def emit(self, *args, **kwargs):
            raise RuntimeError(LEAKY_TEXT)

    manager.alerts = BrokenAlerts()
    builds: list[str] = []

    def engine_factory(database, **kwargs):
        builds.append("build")
        if len(builds) == 1:
            raise RuntimeError(LEAKY_TEXT)
        return IdleEngine(database, **kwargs)

    manager.engine_factory = engine_factory
    running = await run_manager_until(manager, lambda: "m3" in manager.active_bots)

    assert running == {"m3"}
    assert builds == ["build", "build"]  # m2 then m3, in one cycle
    assert {"m1", "m2"} <= set(heartbeat.released)  # a failed start never keeps its ownership
    assert manager.start_blocked("m1") and manager.start_blocked("m2")
    logs = " ".join(str(record.__dict__) for record in caplog.records)
    assert "exchange said" not in logs
    for secret in ALL_SECRET_TEXT:
        assert secret not in logs


def keepalive_tasks():
    return [task for task in asyncio.all_tasks() if task.get_name() == "bot-manager-keepalive" and not task.done()]


async def test_a_dead_manager_loop_takes_its_keepalive_with_it():
    """Re-review N1: if the loop's own error handler fails and start_manager ends, leases stop being renewed."""
    db = await seeded(members=("m1",))
    heartbeat = RecordingHeartbeat()
    heartbeat.fail_error_beat = True  # the error handler's beat fails too, as in a Mongo outage
    manager = BotManager(db, heartbeat=heartbeat, engine_factory=IdleEngine)
    manager.POLL_SECONDS = 0.01
    manager.KEEPALIVE_SECONDS = 0.01

    async def mongo_down(user_ids):
        await asyncio.sleep(0.05)  # let the keepalive tick first
        raise RuntimeError("mongo is down")

    manager.suspended_user_ids = mongo_down
    # Two running bots; m1's engine also fails to stop. Re-review N2: the teardown must still stop both.
    stops: list[str] = []

    class StoppingEngine:
        def __init__(self, user_id, fails):
            self.user_id, self.fails = user_id, fails

        async def stop(self):
            stops.append(self.user_id)
            if self.fails:
                raise RuntimeError(LEAKY_TEXT)

    bot_tasks = {member: asyncio.create_task(asyncio.Event().wait()) for member in ("m1", "m2")}
    manager.active_bots.update(bot_tasks)
    manager.bot_engines.update({"m1": StoppingEngine("m1", True), "m2": StoppingEngine("m2", False)})
    heartbeat.fail_teardown = True
    try:
        with pytest.raises(RuntimeError):
            await asyncio.wait_for(manager.start_manager(), timeout=10)
        assert keepalive_tasks() == []
        renewed = len(heartbeat.renewals)
        await asyncio.sleep(0.1)
        assert len(heartbeat.renewals) == renewed  # nobody renews the leases of an unsupervised worker
        assert heartbeat.statuses[-1] != "running"
        # With Mongo down, every bot task is still cancelled and every engine still stopped.
        assert all(task.cancelled() for task in bot_tasks.values())
        assert stops == ["m1", "m2"]
        assert manager.active_bots == {} and manager.bot_engines == {}

        # Mongo is back: a later shutdown is not blocked by the failed one and finishes the release.
        heartbeat.fail_teardown = False
        await manager.stop_manager()
        assert heartbeat.release_all_calls == 2
        assert heartbeat.lifecycle[-1] == "stopped"
    finally:
        manager.running = False
        for task in keepalive_tasks():
            task.cancel()


async def test_the_keepalive_never_reports_running_over_a_failing_loop():
    """Re-review Minor: an error beat from the loop is not overwritten with "running" by the keepalive."""
    db = await seeded(members=("m1",))
    heartbeat = RecordingHeartbeat()
    manager = BotManager(db, heartbeat=heartbeat, engine_factory=IdleEngine)
    manager.POLL_SECONDS = 0.05
    manager.KEEPALIVE_SECONDS = 0.01

    async def always_failing(user_ids):
        raise RuntimeError("cycle keeps failing")

    manager.suspended_user_ids = always_failing
    task = asyncio.create_task(manager.start_manager())
    try:
        await asyncio.sleep(0.4)
    finally:
        manager.running = False
        await asyncio.wait_for(task, timeout=10)
    first_error = heartbeat.statuses.index("error")
    after = heartbeat.statuses[first_error:]
    assert after.count("error") >= 5  # the keepalive repeats the error status
    assert "running" not in after
