import hashlib
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import delete, func, insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from eduweave.identity import PlatformRole, password_hash, sessions, users

router = APIRouter(prefix="/api/v1")
COOKIE_NAME = "eduweave_session"
COOKIE_PATH = "/api/v1"
SESSION_DURATION = timedelta(hours=12)
EMAIL_PATTERN = re.compile(r"[a-z0-9_+'%-]+(?:\.[a-z0-9_+'%-]+)*@(?:[a-z0-9-]+\.)+[a-z0-9-]+")
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")
DUMMY_HASH = password_hash.hash(secrets.token_urlsafe(32))
PUBLIC_USER = (users.c.id, users.c.email, users.c.role)


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=128, repr=False)

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value: object) -> object:
        if isinstance(value, str):
            address = value.strip().lower()
            if len(address) > 254 or not EMAIL_PATTERN.fullmatch(address):
                raise ValueError("Enter a valid email address")
            return address
        return value


class Registration(Credentials):
    password: str = Field(min_length=15, max_length=128, repr=False)

    @field_validator("email")
    @classmethod
    def reject_demo_address(cls, value: str) -> str:
        if value.endswith("@example.invalid"):
            raise ValueError("This domain is reserved for local demonstration accounts")
        return value


class CurrentUser(BaseModel):
    id: UUID
    email: str
    role: PlatformRole


def same_origin_write(request: Request) -> None:
    origin = request.headers.get("origin")
    scheme = "https" if request.app.state.secure_session_cookie else request.url.scheme
    if request.headers.get("sec-fetch-site") in {"cross-site", "same-site"} or (
        origin is not None and origin != f"{scheme}://{request.url.netloc}"
    ):
        raise HTTPException(403, "Cross-origin authentication request rejected")


def cookie_digest(request: Request) -> str | None:
    token = request.cookies.get(COOKIE_NAME, "")
    if TOKEN_PATTERN.fullmatch(token):
        return hashlib.sha256(token.encode("ascii")).hexdigest()
    return None


def get_current_user(request: Request) -> CurrentUser:
    digest = cookie_digest(request)
    if digest is not None:
        query = (
            select(*PUBLIC_USER)
            .join(sessions, sessions.c.user_id == users.c.id)
            .where(sessions.c.token_digest == digest, sessions.c.expires_at > func.now())
        )
        with request.app.state.db.connect() as connection:
            row = connection.execute(query).mappings().one_or_none()
        if row is not None:
            return CurrentUser.model_validate(row)
    raise HTTPException(401, "Authentication required", headers={"Cache-Control": "no-store"})


@router.post("/auth/register", status_code=201, dependencies=[Depends(same_origin_write)])
def register(data: Registration, request: Request, response: Response) -> CurrentUser:
    query = (
        pg_insert(users)
        .values(email=data.email, password_hash=password_hash.hash(data.password), role="student")
        .on_conflict_do_nothing(index_elements=[users.c.email])
        .returning(*PUBLIC_USER)
    )
    with request.app.state.db.begin() as connection:
        row = connection.execute(query).mappings().one_or_none()
    if row is None:
        raise HTTPException(409, "An account with this email already exists")
    response.headers["Cache-Control"] = "no-store"
    return CurrentUser.model_validate(row)


@router.post("/auth/login", dependencies=[Depends(same_origin_write)])
def login(data: Credentials, request: Request, response: Response) -> CurrentUser:
    query = select(*PUBLIC_USER, users.c.password_hash).where(users.c.email == data.email)
    with request.app.state.db.connect() as connection:
        user = connection.execute(query).mappings().one_or_none()

    valid = password_hash.verify(data.password, user["password_hash"] if user else DUMMY_HASH)
    if not valid or user is None:
        raise HTTPException(401, "Invalid email or password", headers={"Cache-Control": "no-store"})

    token = secrets.token_urlsafe(32)
    token_digest = hashlib.sha256(token.encode("ascii")).hexdigest()
    with request.app.state.db.begin() as connection:
        previous = cookie_digest(request)
        if previous is not None:
            connection.execute(delete(sessions).where(sessions.c.token_digest == previous))
        connection.execute(
            insert(sessions).values(
                token_digest=token_digest,
                user_id=user["id"],
                expires_at=datetime.now(UTC) + SESSION_DURATION,
            )
        )

    response.set_cookie(
        COOKIE_NAME,
        token,
        path=COOKIE_PATH,
        max_age=int(SESSION_DURATION.total_seconds()),
        httponly=True,
        secure=request.app.state.secure_session_cookie,
        samesite="strict",
    )
    response.headers["Cache-Control"] = "no-store"
    return CurrentUser.model_validate(user)


@router.post("/auth/logout", status_code=204, dependencies=[Depends(same_origin_write)])
def logout(request: Request, response: Response) -> None:
    digest = cookie_digest(request)
    if digest is not None:
        with request.app.state.db.begin() as connection:
            connection.execute(delete(sessions).where(sessions.c.token_digest == digest))
    response.delete_cookie(
        COOKIE_NAME,
        path=COOKIE_PATH,
        httponly=True,
        samesite="strict",
        secure=request.app.state.secure_session_cookie,
    )
    response.headers["Cache-Control"] = "no-store"


@router.get("/me")
def me(user: Annotated[CurrentUser, Depends(get_current_user)], response: Response) -> CurrentUser:
    response.headers["Cache-Control"] = "no-store"
    return user
