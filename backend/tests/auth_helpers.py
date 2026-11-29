"""Shared signup helper: signup needs an invite and accepted terms, so tests mint an invite directly."""

import uuid

import httpx

from app_state import db
from services.invite_service_v2 import InviteServiceV2


async def signup_member(client: httpx.AsyncClient, email: str, password: str) -> dict:
    """Sign a member up through the API with a fresh invite and return the response body (token and user)."""
    code, invite = await InviteServiceV2(db).create(f"test-admin-{uuid.uuid4().hex}")
    try:
        response = await client.post("/api/auth/signup", json={"email": email, "password": password, "invite_code": code, "accept_terms": True})
        assert response.status_code == 200, response.text
    finally:
        # The code is single use; the document only needs to live as long as the signup.
        await db.invites.delete_many({"id": invite["id"]})
    return response.json()


async def signup_admin(client: httpx.AsyncClient, email: str, password: str) -> dict:
    """Sign up like signup_member, then give the user the admin role. The token stays valid: roles are read per request."""
    body = await signup_member(client, email, password)
    await db.users.update_one({"id": body["user"]["id"]}, {"$addToSet": {"roles": "admin"}})
    return body
