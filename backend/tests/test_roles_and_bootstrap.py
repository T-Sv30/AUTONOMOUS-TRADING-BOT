import asyncio

from fakes import FakeDB

import api_routes_v3
import auth_core
from services.admin_bootstrap_v2 import AdminBootstrapV2
from services.authorization_v2 import DEFAULT_USER_SCOPES, effective_scopes, normalize_roles, public_user
from services.invite_service_v2 import InviteServiceV2


def test_stored_user_role_reads_as_member():
    assert normalize_roles({"roles": ["user"]}) == {"member"}
    assert normalize_roles({"roles": []}) == {"member"}
    assert normalize_roles({}) == {"member"}
    assert effective_scopes({"roles": ["user"]}) == DEFAULT_USER_SCOPES
    assert public_user({"id": "u", "email": "a@x.io", "roles": ["user"]})["roles"] == ["member"]


async def test_first_signup_without_invite_becomes_admin(monkeypatch):
    fake = FakeDB()
    monkeypatch.setattr(auth_core, "db", fake)
    monkeypatch.setattr(auth_core, "OPS_ADMIN_EMAILS", set())
    bootstrap = AdminBootstrapV2(fake, set())
    assert await bootstrap.may_sign_up_without_invite("first@x.io") is True

    body = await auth_core.signup(auth_core.UserCreate(email="first@x.io", password="correct horse battery", accept_terms=True), "1.2.3.4")

    assert body.user["roles"] == ["admin"]
    assert fake.users.docs[0]["roles"] == ["admin"]
    assert fake.system_flags.docs[0]["user_id"] == body.user["id"]
    # The database is no longer empty: the next signup is an ordinary member.
    code, _ = await InviteServiceV2(fake).create(body.user["id"])
    second = await auth_core.signup(auth_core.UserCreate(email="second@x.io", password="correct horse battery", invite_code=code, accept_terms=True), "1.2.3.4")
    assert second.user["roles"] == ["member"]
    assert "roles" not in fake.users.docs[1]


async def test_two_concurrent_first_signups_make_one_admin():
    fake = FakeDB()
    bootstrap = AdminBootstrapV2(fake, set())
    results = await asyncio.gather(bootstrap.claim_first_admin("u1"), bootstrap.claim_first_admin("u2"))
    assert sorted(results) == [False, True]
    assert len(fake.system_flags.docs) == 1


async def test_env_admin_list_restricts_bootstrap():
    bootstrap = AdminBootstrapV2(FakeDB(), {"owner@x.io"})
    assert await bootstrap.may_sign_up_without_invite("other@x.io") is False
    assert await bootstrap.may_sign_up_without_invite("owner@x.io") is True


async def test_bootstrap_closes_once_a_user_exists():
    fake = FakeDB()
    await fake.users.insert_one({"id": "u1", "email": "a@x.io"})
    assert await AdminBootstrapV2(fake, set()).may_sign_up_without_invite("b@x.io") is False


async def test_env_named_user_gets_admin_on_login():
    fake = FakeDB()
    await fake.users.insert_one({"id": "u1", "email": "owner@x.io", "roles": ["user"]})
    await fake.users.insert_one({"id": "u2", "email": "other@x.io"})
    bootstrap = AdminBootstrapV2(fake, {"owner@x.io"})

    updated = await bootstrap.apply_env_admin(await fake.users.find_one({"id": "u1"}))
    untouched = await bootstrap.apply_env_admin(await fake.users.find_one({"id": "u2"}))

    assert normalize_roles(updated) == {"member", "admin"}
    assert (await fake.users.find_one({"id": "u1"}))["roles"] == ["user", "admin"]
    assert "roles" not in untouched
    again = await bootstrap.apply_env_admin(updated)
    assert again["roles"] == ["user", "admin"]


def test_is_ops_admin_follows_the_role(monkeypatch):
    member = {"id": "m", "email": "m@x.io", "roles": ["member"]}
    admin = {"id": "a", "email": "a@x.io", "roles": ["admin"]}
    # Production: the admin role decides, whatever OPS_ADMIN_ENABLED says.
    monkeypatch.setattr(api_routes_v3, "DEBUG", False)
    for enabled in (True, False):
        monkeypatch.setattr(api_routes_v3, "OPS_ADMIN_ENABLED", enabled)
        assert api_routes_v3.is_ops_admin(member) is False
        assert api_routes_v3.is_ops_admin(admin) is True
    # DEBUG with OPS_ADMIN_ENABLED on: the role decides too.
    monkeypatch.setattr(api_routes_v3, "DEBUG", True)
    monkeypatch.setattr(api_routes_v3, "OPS_ADMIN_ENABLED", True)
    assert api_routes_v3.is_ops_admin(member) is False
    assert api_routes_v3.is_ops_admin(admin) is True
    # DEBUG with OPS_ADMIN_ENABLED off: the dev bypass lets everyone through.
    monkeypatch.setattr(api_routes_v3, "OPS_ADMIN_ENABLED", False)
    assert api_routes_v3.is_ops_admin(member) is True
    assert api_routes_v3.is_ops_admin(admin) is True
