"""M3 task 4: the worker's credential loader reads only the owner's active key."""

import base64
import inspect

import pytest
from fakes import FakeDB
from scripts.generate_credential_keys import generate

import services.credential_loader_v2 as loader_module
from services.credential_loader_v2 import CredentialLoaderV2, CredentialSuspended, NoActiveCredential
from services.credential_vault_v2 import CredentialOpener, CredentialSealer, CredentialVaultError, opener_from_settings
from services.settings_v2 import SettingsV2



@pytest.fixture(scope="module")
def keys():
    pub, priv = generate()
    return CredentialSealer(base64.b64decode(pub)), CredentialOpener(base64.b64decode(priv)), pub, priv


class CapturingFactory:
    def __init__(self):
        self.calls: list[tuple[str, str, str]] = []

    def __call__(self, exchange_id, api_key, api_secret):
        self.calls.append((exchange_id, api_key, api_secret))
        return object()


class RecordingCollection:
    """Wraps the fake collection and records every find_one call and every find call."""

    def __init__(self, inner):
        self.inner = inner
        self.find_one_calls: list[tuple] = []
        self.find_calls: list[tuple] = []

    async def find_one(self, query=None, projection=None, sort=None):
        self.find_one_calls.append((query, projection, sort))
        return await self.inner.find_one(query, projection, sort)

    def find(self, query=None, projection=None):
        self.find_calls.append((query, projection))
        return self.inner.find(query, projection)


class RecordingDB:
    def __init__(self, db):
        self.exchange_credentials = RecordingCollection(db.exchange_credentials)


def record(sealer, record_id, user_id, status, key, *, exchange="kraken", created="2026-12-01T00:00:00+00:00"):
    return {
        "id": record_id,
        "user_id": user_id,
        "exchange": exchange,
        "key_last4": key[-4:],
        "status": status,
        "sealed": sealer.seal({"api_key": key, "api_secret": f"secret-of-{key}"}),
        "created_at": created,
    }


async def seeded(*records):
    db = FakeDB()
    for item in records:
        await db.exchange_credentials.insert_one(item)
    return db


@pytest.mark.asyncio
async def test_loader_returns_only_the_owners_active_key(keys):
    sealer, opener, _, _ = keys
    db = await seeded(record(sealer, "a", "A", "active", "key-of-A"), record(sealer, "b", "B", "active", "key-of-B"))
    factory = CapturingFactory()
    adapter = await CredentialLoaderV2(db, opener, factory).adapter_for("A", "kraken")
    assert factory.calls == [("kraken", "key-of-A", "secret-of-key-of-A")]
    assert adapter is not None
    assert "key-of-B" not in str(factory.calls)


@pytest.mark.asyncio
async def test_loader_reads_the_other_exchange_never(keys):
    sealer, opener, _, _ = keys
    db = await seeded(record(sealer, "a", "A", "active", "kraken-key", exchange="kraken"))
    with pytest.raises(NoActiveCredential):
        await CredentialLoaderV2(db, opener, CapturingFactory()).adapter_for("A", "coinbase_advanced")


def test_loader_has_no_api_that_takes_a_credential_id():
    params = inspect.signature(CredentialLoaderV2.adapter_for).parameters
    assert list(params) == ["self", "user_id", "exchange"]
    public = [name for name in vars(CredentialLoaderV2) if not name.startswith("_")]
    assert public == ["adapter_for"]


@pytest.mark.asyncio
async def test_loader_refuses_another_users_record(keys):
    sealer, opener, _, _ = keys
    db = await seeded(record(sealer, "b", "B", "active", "key-of-B"))
    factory = CapturingFactory()
    with pytest.raises(NoActiveCredential):
        await CredentialLoaderV2(db, opener, factory).adapter_for("A", "kraken")
    assert factory.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["replaced", "pending", "deleted"])
async def test_replaced_pending_and_deleted_records_are_never_opened(keys, status):
    sealer, opener, _, _ = keys
    db = await seeded(record(sealer, "x", "A", status, "key-not-active"))
    factory = CapturingFactory()
    with pytest.raises(NoActiveCredential):
        await CredentialLoaderV2(db, opener, factory).adapter_for("A", "kraken")
    assert factory.calls == []


@pytest.mark.asyncio
async def test_newest_suspended_beats_an_older_active_and_nothing_is_opened(keys):
    sealer, opener, _, _ = keys
    db = await seeded(
        record(sealer, "old", "A", "active", "key-older-active", created="2026-12-01T00:00:00+00:00"),
        record(sealer, "new", "A", "suspended", "key-newer-suspended", created="2026-12-02T00:00:00+00:00"),
    )
    opened = []

    class SpyOpener:
        key_id = opener.key_id

        def open(self, sealed):
            opened.append(sealed)
            return opener.open(sealed)

    factory = CapturingFactory()
    with pytest.raises(CredentialSuspended):
        await CredentialLoaderV2(db, SpyOpener(), factory).adapter_for("A", "kraken")
    assert opened == [] and factory.calls == []


@pytest.mark.asyncio
async def test_suspended_only_raises_suspended(keys):
    sealer, opener, _, _ = keys
    db = await seeded(record(sealer, "s", "A", "suspended", "key-s"))
    with pytest.raises(CredentialSuspended):
        await CredentialLoaderV2(db, opener, CapturingFactory()).adapter_for("A", "kraken")


@pytest.mark.asyncio
async def test_older_suspended_with_newer_active_still_loads_the_active_key(keys):
    sealer, opener, _, _ = keys
    db = await seeded(
        record(sealer, "old", "A", "suspended", "key-old-suspended", created="2026-12-01T00:00:00+00:00"),
        record(sealer, "new", "A", "active", "key-new-active", created="2026-12-02T00:00:00+00:00"),
    )
    factory = CapturingFactory()
    await CredentialLoaderV2(db, opener, factory).adapter_for("A", "kraken")
    assert factory.calls[0][1] == "key-new-active"


@pytest.mark.asyncio
async def test_probe_projection_carries_no_secret_field_and_key_read_filters_owner_and_active(keys):
    sealer, opener, _, _ = keys
    db = RecordingDB(await seeded(record(sealer, "a", "A", "active", "key-of-A")))
    await CredentialLoaderV2(db, opener, CapturingFactory()).adapter_for("A", "kraken")
    calls = db.exchange_credentials.find_one_calls
    assert db.exchange_credentials.find_calls == []
    probes = [c for c in calls if c[0].get("status") != "active"]
    reads = [c for c in calls if c[0].get("status") == "active"]
    assert len(probes) == 1 and len(reads) == 1
    probe_query, probe_projection, _ = probes[0]
    assert probe_query == {"user_id": "A", "exchange": "kraken"}
    assert probe_projection and all(value == 1 for key, value in probe_projection.items() if key != "_id")
    assert set(probe_projection) <= {"_id", "id", "status", "created_at", "replaced_at", "deleted_at", "suspended_at"}
    assert "sealed" not in probe_projection
    assert reads[0][0] == {"user_id": "A", "exchange": "kraken", "status": "active"}


@pytest.mark.asyncio
async def test_errors_carry_no_key_material(keys):
    sealer, opener, _, _ = keys
    bad = record(sealer, "a", "A", "active", "key-of-A")
    bad["sealed"] = {**bad["sealed"], "token": "garbage"}
    db = await seeded(bad)
    with pytest.raises(CredentialVaultError) as exc:
        await CredentialLoaderV2(db, opener, CapturingFactory()).adapter_for("A", "kraken")
    assert "key-of-A" not in str(exc.value) and "garbage" not in str(exc.value)
    with pytest.raises(NoActiveCredential) as exc2:
        await CredentialLoaderV2(await seeded(), opener, CapturingFactory()).adapter_for("A", "kraken")
    assert "key-of" not in str(exc2.value) and "secret" not in str(exc2.value)


def test_api_process_cannot_build_a_loader(keys):
    api_settings = SettingsV2(debug=False, runtime_role="api", jwt_secret="x" * 40)
    opener = opener_from_settings(api_settings)
    assert opener is None
    with pytest.raises(ValueError):
        CredentialLoaderV2(FakeDB(), opener)


def test_loader_gets_its_opener_only_from_settings_helper():
    source = inspect.getsource(loader_module)
    assert "CredentialOpener(" not in source and "private_key" not in source
