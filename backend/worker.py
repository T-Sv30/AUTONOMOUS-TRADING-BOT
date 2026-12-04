import asyncio
import logging
import signal
from datetime import UTC, datetime

from app_state import client, db
from runtime_config import RUNTIME_ROLE, RuntimeRole
from services.bot_manager import BotManager
from services.coinbase_live_execution_adapter_v2 import CoinbaseLiveExecutionAdapterV2
from services.credential_health_v2 import DUE_SWEEP_SECONDS, CredentialHealthV2
from services.credential_loader_v2 import CredentialLoaderV2
from services.credential_sweep_v2 import CredentialSweepV2
from services.credential_vault_v2 import opener_from_settings
from services.exchange_credential_service_v2 import SUPPORTED_EXCHANGES
from services.live_balance_reconciler_v2 import RECONCILE_INTERVAL_SECONDS, LiveBalanceReconcilerV2
from services.live_trading_service_v2 import LiveTradingServiceV2
from services.settings_v2 import SETTINGS
from services.structured_logging import configure_logging, log_event
from services.unknown_order_resolver_v2 import RESOLVE_INTERVAL_SECONDS, UnknownOrderResolverV2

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


def build_unknown_order_resolver(database) -> UnknownOrderResolverV2:
    """The unknown-order resolver. Without the credential private key it resolves operator orders only, and leaves
    orders placed with a member's key unknown, with an alert."""
    opener = opener_from_settings(SETTINGS)
    loader = CredentialLoaderV2(database, opener) if opener is not None else None
    return UnknownOrderResolverV2(database, LiveTradingServiceV2(database), loader)


async def resolve_unknown_orders_once(resolver: UnknownOrderResolverV2) -> None:
    """One pass over the submit_unknown orders. A failed pass is logged by class name, never raised: an order left
    unknown keeps blocking its member's live orders anyway."""
    try:
        results = await resolver.resolve_all(datetime.now(UTC))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log_event(logger, logging.ERROR, "unknown_order_resolve_failed", error=exc.__class__.__name__)
        return
    if results:
        unresolved = sum(1 for result in results if result.get("status") == "submit_unknown")
        log_event(logger, logging.INFO, "unknown_orders_checked", checked=len(results), unresolved=unresolved)


async def run_unknown_order_resolver(resolver: UnknownOrderResolverV2, stop_requested, interval: float = RESOLVE_INTERVAL_SECONDS) -> None:
    """Resolve again every interval (5 minutes) after the startup pass."""
    while not stop_requested():
        await asyncio.sleep(interval)
        if stop_requested():
            break
        await resolve_unknown_orders_once(resolver)


def build_live_balance_reconciler(database) -> LiveBalanceReconcilerV2:
    """The balance-to-ledger reconciler. Without the credential private key, member-key balances cannot be read: each
    such check counts as a failed read (never as "no gap") and alerts from the third in a row."""
    opener = opener_from_settings(SETTINGS)
    loader = CredentialLoaderV2(database, opener) if opener is not None else None
    return LiveBalanceReconcilerV2(database, loader, CoinbaseLiveExecutionAdapterV2())


async def reconcile_live_balances_once(reconciler: LiveBalanceReconcilerV2) -> None:
    """One pass over the members with an open live position. A failed pass is logged by class name, never raised."""
    try:
        results = await reconciler.run_once(datetime.now(UTC))
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log_event(logger, logging.ERROR, "live_balance_reconcile_failed", error=exc.__class__.__name__)
        return
    if results:
        gaps = sum(1 for result in results if result.get("status") == "gap")
        unchecked = sum(1 for result in results if result.get("status") not in ("ok", "gap"))
        log_event(logger, logging.INFO, "live_balances_reconciled", checked=len(results), gaps=gaps, unchecked=unchecked)


async def run_live_balance_reconciler(reconciler: LiveBalanceReconcilerV2, stop_requested, interval: float = RECONCILE_INTERVAL_SECONDS) -> None:
    """Compare exchange balances with the live book every interval (15 minutes)."""
    while not stop_requested():
        await asyncio.sleep(interval)
        if stop_requested():
            break
        await reconcile_live_balances_once(reconciler)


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
    # Before any bot starts: settle the orders a crash or a lost answer left unknown. Never re-submits one.
    resolver = build_unknown_order_resolver(db)
    await resolve_unknown_orders_once(resolver)
    manager_task = asyncio.create_task(manager.start_manager(), name="bot-manager")
    sweep_task = asyncio.create_task(CredentialSweepV2(db).run_forever(stop_event.is_set), name="credential-sweep")
    background = [
        sweep_task,
        asyncio.create_task(run_unknown_order_resolver(resolver, stop_event.is_set), name="unknown-order-resolver"),
        asyncio.create_task(run_live_balance_reconciler(build_live_balance_reconciler(db), stop_event.is_set), name="live-balance-reconciler"),
    ]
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
