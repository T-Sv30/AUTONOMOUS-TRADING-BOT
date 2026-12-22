"""Shared pytest configuration.

app_state creates one Motor client at import time. Motor binds to the event
loop that first uses it, so every async test must share one session-scoped
loop; otherwise later tests fail with "Event loop is closed".
"""

import atexit
import os
import uuid

import pytest
import pytest_asyncio
from motor.motor_asyncio import AsyncIOMotorClient
from pytest_asyncio import is_async_test

os.environ.setdefault("MARKET_DATA_SOURCE", "simulated")


def pytest_collection_modifyitems(items):
    session_loop = pytest.mark.asyncio(loop_scope="session")
    for item in items:
        if is_async_test(item):
            item.add_marker(session_loop, append=False)


class MongoUnavailableError(RuntimeError):
    """Raised in CI when MONGO_URL is unset or the server is unreachable."""


def require_mongo() -> str:
    """Resolve the MONGO_URL for real-Mongo tests.

    Strict skip rule (owner 2026-12-21): skip **only** when `MONGO_URL` is unset
    AND `CI` is unset. In CI (`CI=true`, set by GitHub Actions on every job) a
    missing or unreachable Mongo must fail the test, not skip it — a silent
    Mongo outage or a renamed env var must never hide the queue's safety tests.
    """
    mongo_url = os.environ.get("MONGO_URL")
    ci = os.environ.get("CI")
    if not mongo_url:
        if not ci:
            pytest.skip("MONGO_URL not set and not running in CI; skipping real-Mongo test")
        raise MongoUnavailableError("MONGO_URL is required in CI but was not set")
    return mongo_url


def _drop_db_best_effort(mongo_url: str, db_name: str) -> None:
    try:
        from pymongo import MongoClient

        with MongoClient(mongo_url, serverSelectionTimeoutMS=2000) as client:
            client.drop_database(db_name)
    except Exception:  # noqa: S110  — best-effort cleanup only; must not break process teardown.
        pass


@pytest_asyncio.fixture(scope="module")
async def mongo_fixture():
    """Module-scoped real-Mongo fixture for queue atomicity tests.

    - Connects with serverSelectionTimeoutMS=2000 and pings immediately, so an
      unreachable MONGO_URL fails within 2 s rather than hanging the suite.
    - Uses a throwaway db name per module so tests cannot clobber
      `trading_bot_ci` (the backend-tests job's app database).
    - Runs the app's index creation on the throwaway db via
      `MongoIndexServiceV2.ensure_indexes` so unique indexes exist before any
      atomicity-dependent test runs (otherwise tombstone-race tests pass for
      the wrong reason).
    - Drops the throwaway db on teardown, with a best-effort `atexit` handler
      as well so an aborted test run does not leak databases.
    """
    mongo_url = require_mongo()
    db_name = f"trading_bot_test_{uuid.uuid4().hex[:8]}"
    assert db_name != "trading_bot_ci", "mongo_fixture must never use the app db name"

    client = AsyncIOMotorClient(mongo_url, serverSelectionTimeoutMS=2000)
    try:
        await client.admin.command("ping")
    except Exception as exc:
        client.close()
        raise MongoUnavailableError(f"MONGO_URL unreachable: {exc}") from exc

    db = client[db_name]

    atexit_handler = lambda: _drop_db_best_effort(mongo_url, db_name)  # noqa: E731
    atexit.register(atexit_handler)

    from services.mongo_indexes_v2 import MongoIndexServiceV2

    index_result = await MongoIndexServiceV2(db).ensure_indexes()
    assert index_result.get("status") in {"ok", "degraded"}

    try:
        yield {"client": client, "db": db, "db_name": db_name, "mongo_url": mongo_url}
    finally:
        try:
            await client.drop_database(db_name)
        finally:
            client.close()
            try:
                atexit.unregister(atexit_handler)
            except Exception:  # noqa: S110  — atexit handler may have already run; benign.
                pass
