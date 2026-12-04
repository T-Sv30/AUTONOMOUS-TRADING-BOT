import asyncio
import logging
import signal
from datetime import UTC, datetime

from app_state import client, db
from runtime_config import RUNTIME_ROLE, RuntimeRole
from services.bot_manager import BotManager
from services.credential_health_v2 import DUE_SWEEP_SECONDS, CredentialHealthV2
from services.credential_sweep_v2 import CredentialSweepV2
from services.credential_vault_v2 import opener_from_settings
from services.exchange_credential_service_v2 import SUPPORTED_EXCHANGES
from services.settings_v2 import SETTINGS
from services.structured_logging import configure_logging, log_event

configure_logging()
logger = logging.getLogger(__name__)


def build_credential_health(database) -> CredentialHealthV2 | None:
    """The key health checker, or None when this process holds no credential private key."""
    opener = opener_from_settings(SETTINGS)
    if opener is None:
        log_event(logger, logging.WARNING, "credential_health_disabled", reason="no_credential_private_key")
        return None
    return CredentialHealthV2(database, opener, {name: cls() for name, cls in SUPPORTED_EXCHANGES.items()}, None)


async def run_credential_health(health: CredentialHealthV2, stop_requested) -> None:
    """Re-check due keys every DUE_SWEEP_SECONDS, oldest first. A failed sweep is logged by class name, never raised."""
    while not stop_requested():
        try:
            await health.check_due(datetime.now(UTC))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log_event(logger, logging.ERROR, "credential_health_sweep_failed", error=exc.__class__.__name__)
        await asyncio.sleep(DUE_SWEEP_SECONDS)


async def run_worker() -> None:
    """Run the autonomous paper bot worker as a dedicated process.

    The worker owns BotManager polling and paper bot task lifecycle. It does not
    expose HTTP and it does not enable autonomous live trading.
    """
    if RUNTIME_ROLE not in {RuntimeRole.WORKER, RuntimeRole.ALL}:
        log_event(logger, logging.WARNING, "worker_started_with_non_worker_role", runtime_role=RUNTIME_ROLE.value)

    health = build_credential_health(db)
    manager = BotManager(db, health=health)
    stop_event = asyncio.Event()

    def request_stop(signum=None):
        log_event(logger, logging.INFO, "worker_stop_requested", signal=signum)
        manager.running = False
        stop_event.set()

    loop = asyncio.get_running_loop()
    for signame in ("SIGINT", "SIGTERM"):
        signum = getattr(signal, signame, None)
        if signum is None:
            continue
        try:
            loop.add_signal_handler(signum, request_stop, signame)
        except NotImplementedError:
            signal.signal(signum, lambda *_, name=signame: request_stop(name))

    log_event(logger, logging.INFO, "worker_starting", runtime_role=RUNTIME_ROLE.value)
    manager_task = asyncio.create_task(manager.start_manager(), name="bot-manager")
    sweep_task = asyncio.create_task(CredentialSweepV2(db).run_forever(stop_event.is_set), name="credential-sweep")
    background = [sweep_task]
    if health is not None:
        background.append(asyncio.create_task(run_credential_health(health, stop_event.is_set), name="credential-health"))
    try:
        await stop_event.wait()
    except asyncio.CancelledError:
        request_stop("cancelled")
        raise
    finally:
        manager.running = False
        for task in background:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        manager_task.cancel()
        try:
            await manager_task
        except asyncio.CancelledError:
            pass
        await manager.stop_manager()
        client.close()
        log_event(logger, logging.INFO, "worker_stopped", runtime_role=RUNTIME_ROLE.value)


def main() -> None:
    asyncio.run(run_worker())


if __name__ == "__main__":
    main()
