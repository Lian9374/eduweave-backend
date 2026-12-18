import hashlib
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select, update

from eduweave.auth import COOKIE_NAME, COOKIE_PATH
from eduweave.identity import sessions, users
from eduweave.main import app


@pytest.fixture
def account(monkeypatch):
    database_url = os.getenv("EDUWEAVE_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Set EDUWEAVE_TEST_DATABASE_URL to a migrated, isolated PostgreSQL database")
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "false")
    payload = {"email": f"auth-{uuid4().hex}@example.com", "password": "local-test-passphrase"}
    with TestClient(app) as client:
        try:
            yield client, payload
        finally:
            with app.state.db.begin() as connection:
                connection.execute(delete(users).where(users.c.email == payload["email"]))


def test_register_login_and_me(account):
    client, payload = account
    signup = client.post("/api/v1/auth/register", json=payload)
    assert signup.status_code == 201
    assert signup.json() == {
        "id": signup.json()["id"],
        "email": payload["email"],
        "role": "student",
    }
    assert client.get("/api/v1/me").status_code == 401
    duplicate = client.post(
        "/api/v1/auth/register", json={**payload, "email": payload["email"].upper()}
    )
    assert duplicate.status_code == 409

    with app.state.db.connect() as connection:
        digest = connection.scalar(
            select(users.c.password_hash).where(users.c.email == payload["email"])
        )
        assert digest.startswith("$argon2id$")
        assert payload["password"] not in digest

    signed_in = client.post("/api/v1/auth/login", json=payload)
    assert signed_in.status_code == 200
    assert signed_in.json() == signup.json()
    cookie = signed_in.headers["set-cookie"]
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie and "Max-Age=43200" in cookie
    me = client.get("/api/v1/me", headers={"X-User-Id": str(uuid4()), "X-Role": "admin"})
    assert me.status_code == 200
    assert me.json() == signup.json()
    assert me.headers["cache-control"] == "no-store"


def test_wrong_credentials_do_not_start_session(account):
    client, payload = account
    assert client.post("/api/v1/auth/register", json=payload).status_code == 201
    wrong = client.post("/api/v1/auth/login", json={**payload, "password": "wrong"})
    unknown = client.post("/api/v1/auth/login", json={**payload, "email": "unknown@example.com"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()
    assert "set-cookie" not in wrong.headers
    assert client.get("/api/v1/me").status_code == 401


def test_server_rejects_expired_session(account):
    client, payload = account
    assert client.post("/api/v1/auth/register", json=payload).status_code == 201
    assert client.post("/api/v1/auth/login", json=payload).status_code == 200
    token = client.cookies.get(COOKIE_NAME)
    digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    with app.state.db.begin() as connection:
        updated = connection.execute(
            update(sessions)
            .where(sessions.c.token_digest == digest)
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        assert updated.rowcount == 1
    assert client.get("/api/v1/me").status_code == 401


def test_logout_revokes_previous_cookie(account):
    client, payload = account
    assert client.post("/api/v1/auth/register", json=payload).status_code == 201
    assert client.post("/api/v1/auth/login", json=payload).status_code == 200
    previous_token = client.cookies.get(COOKIE_NAME)
    signed_out = client.post("/api/v1/auth/logout")
    assert signed_out.status_code == 204
    assert signed_out.content == b""
    assert "Max-Age=0" in signed_out.headers["set-cookie"]
    assert client.get("/api/v1/me").status_code == 401
    client.cookies.set(COOKIE_NAME, previous_token, path=COOKIE_PATH)
    assert client.get("/api/v1/me").status_code == 401
    assert client.post("/api/v1/auth/logout").status_code == 204


@pytest.mark.parametrize(
    "extra", [{"role": "admin"}, {"platform_role": "teacher"}, {"id": str(uuid4())}]
)
def test_registration_rejects_identity_fields(account, extra):
    client, payload = account
    response = client.post("/api/v1/auth/register", json={**payload, **extra})
    assert response.status_code == 422
    assert payload["password"] not in response.text
    assert client.post("/api/v1/auth/login", json=payload).status_code == 401


def test_invalid_password_is_not_echoed(account):
    client, payload = account
    invalid_password = "do-not-echo"
    response = client.post("/api/v1/auth/register", json={**payload, "password": invalid_password})
    assert response.status_code == 422
    assert invalid_password not in response.text


def test_cross_origin_post_does_not_revoke_valid_session(account):
    client, payload = account
    assert client.post("/api/v1/auth/register", json=payload).status_code == 201
    assert client.post("/api/v1/auth/login", json=payload).status_code == 200
    denied = client.post("/api/v1/auth/logout", headers={"Origin": "http://other.example.com"})
    assert denied.status_code == 403
    assert client.get("/api/v1/me").status_code == 200
