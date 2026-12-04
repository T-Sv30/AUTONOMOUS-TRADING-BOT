"""The worker's bot manager: one async paper bot per member, each with its own adapter.

M3 rules (Task 6, ruling R-6A):
- At most MAX_ACTIVE_BOTS active configs are run. Past that, the manager logs bot_capacity_exceeded at CRITICAL,
  alerts every admin (deduplicated for an hour) and starts no new bot that cycle; running bots keep running.
  No member is ever dropped silently. Raising the cap is a code change.
- start_bot health-checks the member's active exchange keys first, then gives the member's engine its own
  PaperExecutionAdapterV2 fed by the shared market data. No key-backed adapter is built here: every bot is paper.
- A refused start (a suspended or unreadable key, a failed check, a config asking for more than paper) alerts the
  member and every admin by reason or exception class name only, releases the ownership and backs off; other
  members are unaffected.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from services.alert_service import AlertService
from services.bot_engine import BotEngine
from services.credential_health_v2 import METADATA_PROJECTION, CredentialHealthV2
from services.market_data_service import MarketDataService
from services.paper_execution_adapter_v2 import PaperExecutionAdapterV2
from services.structured_logging import log_event
from services.worker_heartbeat_service_v2 import WorkerHeartbeatServiceV2

logger = logging.getLogger(__name__)

MAX_ACTIVE_BOTS = 100
CAPACITY_ALERT = "bot_capacity_exceeded"
START_BLOCKED_ALERT = "bot_start_blocked"
ADMIN_START_BLOCKED_ALERT = "member_bot_start_blocked"
ALERT_DEDUPE_SECONDS = 3600
# A refused start is not retried before this, so a broken key is not re-checked every poll.
START_RETRY_SECONDS = 300
PAPER = "paper"


class StartRefused(Exception):
    """A member's bot may not start. The reason is a fixed word or an exception class name, never error text."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class BotManager:
    """Manages paper bot instances with worker lifecycle and ownership renewal."""

    POLL_SECONDS = 5
    # Ownership leases (45 s TTL) and the heartbeat are refreshed this often by a task of their own, so a slow start
    # (a live key check can take 10 s per key) never lets a running bot's lease lapse or the worker look stale.
    KEEPALIVE_SECONDS = 10

    def __init__(
        self,
        db,
        heartbeat: WorkerHeartbeatServiceV2 | None = None,
        *,
        market: MarketDataService | None = None,
        health: CredentialHealthV2 | None = None,
        alerts: AlertService | None = None,
        engine_factory: Callable[..., BotEngine] = BotEngine,
        clock: Callable[[], datetime] | None = None,
    ):
        self.db = db
        self.active_bots: dict[str, asyncio.Task] = {}
        self.bot_engines: dict[str, BotEngine] = {}
        self.running = False
        self.stopping = False
        self._stopped = False  # set by a stop_manager that finished every step; a partial stop can be retried
        self.heartbeat = heartbeat or WorkerHeartbeatServiceV2(db)
        # The worker's key health checker; None where no credential private key is held (then a keyed member is refused).
        self.health = health
        self.alerts = alerts or AlertService(db)
        self.engine_factory = engine_factory
        self.clock = clock or (lambda: datetime.now(UTC))
        self._market = market
        self._owns_market = market is None
        self._blocked_until: dict[str, datetime] = {}
        # Members whose start is in progress: their ownership is held and renewed while their keys are checked.
        self._starting: set[str] = set()
        # The main loop's last outcome; the keepalive reports it and never overwrites an error with "running".
        self._loop_status = "running"
        self._loop_error: str | None = None

    @property
    def market(self) -> MarketDataService:
        """The market data every member's paper adapter reads; created on first use when none was injected."""
        if self._market is None:
            self._market = MarketDataService(db=self.db)
        return self._market

    async def start_manager(self):
        """Start the bot manager and monitor active paper bot configs."""
        self.running = True
        self.stopping = False
        self._stopped = False
        logger.info("Bot Manager started")
        await self.heartbeat.mark_lifecycle(role="worker", status="starting", active_bots=[])
        self._loop_status, self._loop_error = "running", None
        keepalive = asyncio.create_task(self.keepalive(), name="bot-manager-keepalive")
        # Whatever ends this loop (a stop, a cancellation, or its own error handler failing), the keepalive goes with
        # it: a dead loop must never leave leases renewed and the worker reported as running.
        try:
            while self.running:
                try:
                    active_user_ids = list(self.active_bots.keys())
                    await self.heartbeat.renew_active_ownerships(self.held_ownerships())
                    await self.heartbeat.beat(role="worker", status=self._loop_status, active_bots=active_user_ids, metadata=self._status_metadata())

                    active_configs = await self.db.bot_configs.find({"is_active": True}, {"_id": 0}).to_list(MAX_ACTIVE_BOTS + 1)
                    over_capacity = len(active_configs) > MAX_ACTIVE_BOTS
                    if over_capacity:
                        await self.report_capacity_exceeded()

                    suspended = await self.suspended_user_ids([config["user_id"] for config in active_configs] + list(self.active_bots.keys()))

                    # Over capacity, no new bot starts this cycle; running bots keep running.
                    for config in [] if over_capacity else active_configs:
                        if config["user_id"] in suspended:
                            continue
                        user_id = config["user_id"]
                        if self.start_blocked(user_id):
                            continue
                        if user_id not in self.active_bots or self.active_bots[user_id].done():
                            await self.acquire_and_start(user_id)

                    for user_id in list(self.active_bots.keys()):
                        config = await self.db.bot_configs.find_one({"user_id": user_id})
                        if not config or not config.get("is_active") or user_id in suspended:
                            logger.info("Stopping bot for user %s", user_id)
                            await self.stop_bot(user_id, reason="config_inactive")

                    # Only a full cycle clears an error: until then every beat, the keepalive's included, says "error".
                    self._loop_status, self._loop_error = "running", None
                    await asyncio.sleep(self.POLL_SECONDS)

                except asyncio.CancelledError:
                    logger.info("Bot manager received cancellation")
                    break
                except Exception as exc:
                    logger.error("Bot manager error: %s", exc.__class__.__name__)
                    self._loop_status, self._loop_error = "error", exc.__class__.__name__
                    await self.heartbeat.beat(
                        role="worker", status="error", active_bots=list(self.active_bots.keys()), metadata={"error": exc.__class__.__name__}
                    )
                    await asyncio.sleep(self.POLL_SECONDS)
        finally:
            try:
                await self._stop_keepalive(keepalive)
            finally:
                await self.stop_manager()

    @staticmethod
    async def _stop_keepalive(keepalive: asyncio.Task) -> None:
        """Cancel and await the keepalive. Swallows only its own cancellation, never one aimed at this task."""
        keepalive.cancel()
        try:
            await keepalive
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise

    def _status_metadata(self) -> dict[str, str] | None:
        return {"error": self._loop_error} if self._loop_error else None

    def held_ownerships(self) -> list[str]:
        """Every bot ownership this manager holds: running bots and starts in progress."""
        return sorted(set(self.active_bots) | self._starting)

    async def keepalive(self) -> None:
        """Renew held ownerships and beat every KEEPALIVE_SECONDS, independent of how long the start loop takes."""
        while self.running:
            await asyncio.sleep(self.KEEPALIVE_SECONDS)
            if not self.running:
                break
            try:
                await self.heartbeat.renew_active_ownerships(self.held_ownerships())
                await self.heartbeat.beat(
                    role="worker", status=self._loop_status, active_bots=list(self.active_bots.keys()), metadata=self._status_metadata()
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # class name only; the next tick tries again
                log_event(logger, logging.ERROR, "bot_manager_keepalive_failed", error=exc.__class__.__name__)

    async def acquire_and_start(self, user_id: str) -> None:
        """Acquire one member's ownership and start their bot. Any failure stops only this member."""
        acquired = False
        try:
            acquired = await self.heartbeat.acquire_bot_ownership(user_id)
            if not acquired:
                logger.info("Bot ownership held by another worker for user %s", user_id)
                return
            logger.info("Starting bot for user %s", user_id)
            await self.start_bot(user_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # start_bot handles its own failures; this guards the acquire and anything unforeseen
            log_event(logger, logging.ERROR, "bot_start_failed", user_id=user_id, error=exc.__class__.__name__)
            if acquired and user_id not in self.active_bots:
                await self.release_quietly(user_id)

    async def release_quietly(self, user_id: str) -> bool:
        try:
            await self.heartbeat.release_bot_ownership(user_id)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # the lease then expires on its own after its TTL
            log_event(logger, logging.ERROR, "bot_ownership_release_failed", user_id=user_id, error=exc.__class__.__name__)
            return False

    async def suspended_user_ids(self, user_ids: list[str]) -> set[str]:
        """One batched query per cycle: which of these users an admin has suspended."""
        if not user_ids:
            return set()
        users = await self.db.users.find({"id": {"$in": list(set(user_ids))}, "status": "suspended"}, {"_id": 0, "id": 1}).to_list(None)
        return {user["id"] for user in users}

    async def admin_ids(self) -> list[str]:
        admins = await self.db.users.find({"roles": "admin", "status": {"$ne": "suspended"}}, {"_id": 0, "id": 1}).to_list(None)
        return [admin["id"] for admin in admins]

    async def report_capacity_exceeded(self) -> None:
        """More active configs than MAX_ACTIVE_BOTS: a critical log and a critical alert to every admin, never a silent drop."""
        count = await self.db.bot_configs.count_documents({"is_active": True})
        log_event(logger, logging.CRITICAL, CAPACITY_ALERT, active_configs=count, max_active_bots=MAX_ACTIVE_BOTS)
        context = {"active_configs": count, "max_active_bots": MAX_ACTIVE_BOTS}
        message = (
            f"{count} bots are active, over the limit of {MAX_ACTIVE_BOTS}. No new bot starts until the count is at "
            "or below the limit; running bots keep running. Raising the limit is a code change."
        )
        for admin_id in await self.admin_ids():
            await self.alerts.emit(admin_id, CAPACITY_ALERT, "critical", message, context, dedupe_seconds=ALERT_DEDUPE_SECONDS)

    def start_blocked(self, user_id: str) -> bool:
        """True while a refused start backs off."""
        until = self._blocked_until.get(user_id)
        if until is None:
            return False
        if self.clock() >= until:
            del self._blocked_until[user_id]
            return False
        return True

    async def check_member_keys(self, user_id: str, config: dict[str, Any]) -> None:
        """Health-check the member's active keys (on the bot's exchange, if it names one). Raises StartRefused."""
        query: dict[str, Any] = {"user_id": user_id, "status": "active"}
        if config.get("exchange"):
            query["exchange"] = config["exchange"]
        credentials = await self.db.exchange_credentials.find(query, METADATA_PROJECTION).to_list(None)
        if not credentials:
            return  # a paper member without a key starts normally
        if self.health is None:
            raise StartRefused("credential_check_unavailable")
        for credential in credentials:
            credential.pop("sealed", None)
            result = await self.health.check(credential, self.clock())
            if result.suspended:
                raise StartRefused(result.outcome)

    async def build_adapter(self, user_id: str) -> PaperExecutionAdapterV2:
        """The member's own adapter. M3: a new paper adapter per member, fed by the shared market data. Raises StartRefused."""
        config = await self.db.bot_configs.find_one({"user_id": user_id}, {"_id": 0}) or {}
        if config.get("execution_mode", PAPER) != PAPER:
            raise StartRefused("not_paper")
        await self.check_member_keys(user_id, config)
        return PaperExecutionAdapterV2(market_data=self.market)

    async def refuse_start(self, user_id: str, reason: str) -> None:
        """Alert the member and every admin, release the ownership and back off. Only this member is touched."""
        self._blocked_until[user_id] = self.clock() + timedelta(seconds=START_RETRY_SECONDS)
        log_event(logger, logging.WARNING, START_BLOCKED_ALERT, user_id=user_id, reason=reason)
        context = {"reason": reason}
        try:
            await self.alert_start_refused(user_id, reason, context)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # a broken alert path never stops another member's start; class name only
            log_event(logger, logging.ERROR, "bot_start_blocked_alert_failed", user_id=user_id, error=exc.__class__.__name__)
        finally:
            await self.release_quietly(user_id)

    async def alert_start_refused(self, user_id: str, reason: str, context: dict[str, Any]) -> None:
        await self.alerts.emit(
            user_id,
            START_BLOCKED_ALERT,
            "critical",
            f"Your bot did not start ({reason}). Check your exchange key; the bot is retried in a few minutes.",
            context,
            dedupe_seconds=ALERT_DEDUPE_SECONDS,
        )
        for admin_id in await self.admin_ids():
            if admin_id == user_id:
                continue
            await self.alerts.emit(
                admin_id,
                ADMIN_START_BLOCKED_ALERT,
                "critical",
                f"A member's bot did not start ({reason}).",
                {**context, "member_id": user_id},
                dedupe_seconds=ALERT_DEDUPE_SECONDS,
                dedupe_field="member_id",  # one open alert per member, not one for all members
            )

    async def start_bot(self, user_id: str):
        """Start a paper bot for a specific user, after checking their keys, with their own adapter."""
        if user_id in self.active_bots and not self.active_bots[user_id].done():
            logger.info("Bot already running for user %s", user_id)
            return
        if self.start_blocked(user_id):
            return

        self._starting.add(user_id)  # the keepalive renews this member's ownership while their keys are checked
        try:
            try:
                adapter = await self.build_adapter(user_id)
            except StartRefused as refusal:
                await self.refuse_start(user_id, refusal.reason)
                return
            except Exception as exc:  # recorded by class name only: the text may echo key material
                await self.refuse_start(user_id, exc.__class__.__name__)
                return

            try:
                bot_engine = self.engine_factory(self.db, market=self.market, adapter=adapter, owns_market=False)
                task = asyncio.create_task(bot_engine.start(user_id), name=f"paper-bot-{user_id}")
            except Exception as exc:  # class name only; the ownership is released in refuse_start
                await self.refuse_start(user_id, exc.__class__.__name__)
                return
            self.bot_engines[user_id] = bot_engine
            self.active_bots[user_id] = task
            logger.info("Bot started for user %s", user_id)
        finally:
            self._starting.discard(user_id)

    async def stop_bot(self, user_id: str, reason: str = "operator_stop") -> bool:
        """Stop a paper bot for a specific user and release ownership.

        The local teardown (cancel the task, stop the engine) always happens. The release is best-effort, so a
        Mongo outage never leaves an engine running. Returns False if any step failed (logged by class name only).
        """
        clean = True
        # Cancel the running cycle first so it cannot open a new market data session after the engine stops.
        task = self.active_bots.pop(user_id, None)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                log_event(logger, logging.ERROR, "bot_task_failed_on_stop", user_id=user_id, error=exc.__class__.__name__)

        engine = self.bot_engines.pop(user_id, None)
        if engine is not None:
            try:
                await engine.stop()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                clean = False
                log_event(logger, logging.ERROR, "bot_engine_stop_failed", user_id=user_id, error=exc.__class__.__name__)

        if not await self.release_quietly(user_id):
            clean = False
        logger.info("Bot stopped for user %s: %s", user_id, reason)
        return clean

    async def _best_effort(self, event: str, call: Callable[[], Awaitable[Any]], default: Any = None) -> tuple[bool, Any]:
        """Run one heartbeat or Mongo step of the teardown; a failure is logged by class name and never stops the rest."""
        try:
            return True, await call()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log_event(logger, logging.ERROR, event, error=exc.__class__.__name__)
            return False, default

    async def stop_manager(self):
        """Stop the bot manager and all running paper bots.

        Every bot is stopped locally even if Mongo is down; the heartbeat and release calls are best-effort. A stop
        that could not finish (a failed release or mark) is not latched, so a later stop_manager finishes the job.
        """
        if self.stopping or self._stopped:
            return
        self.stopping = True
        self.running = False
        clean = True
        try:
            ok, _ = await self._best_effort(
                "bot_manager_mark_stopping_failed",
                lambda: self.heartbeat.mark_lifecycle(role="worker", status="stopping", active_bots=list(self.active_bots.keys())),
            )
            clean &= ok

            # One bot's failing stop or release never keeps the others running.
            for user_id in list(dict.fromkeys([*self.active_bots, *self.bot_engines])):
                clean &= (await self.stop_bot(user_id, reason="manager_shutdown")) is not False

            ok, released = await self._best_effort("bot_manager_release_all_failed", self.heartbeat.release_all_owned_bots, default=0)
            clean &= ok
            if self._owns_market and self._market is not None:
                await self._best_effort("bot_manager_market_close_failed", self._market.close)
                self._market = None
            ok, _ = await self._best_effort(
                "bot_manager_mark_stopped_failed",
                lambda: self.heartbeat.mark_stopped(role="worker", metadata={"released_ownerships": released}),
            )
            clean &= ok
            self._stopped = clean
            logger.info("Bot Manager stopped" if clean else "Bot Manager stopped locally; heartbeat or release steps failed")
        finally:
            self.stopping = False
