import os
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, insert, select

from eduweave.auth import COOKIE_NAME, COOKIE_PATH
from eduweave.course_models import course_changes, course_members, courses
from eduweave.course_permissions import CourseNotFound, require_course_access
from eduweave.identity import password_hash, users
from eduweave.main import app

COURSES = "/api/v1/courses"
PASSWORD = "local-course-test-passphrase"


@pytest.fixture
def sandbox(monkeypatch):
    database_url = os.getenv("EDUWEAVE_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Set EDUWEAVE_TEST_DATABASE_URL to a migrated, isolated PostgreSQL database")
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "false")
    roles = {
        "a": "teacher",
        "b": "student",
        "c": "student",
        "admin": "admin",
        "other_teacher": "teacher",
    }
    ids = {name: uuid4() for name in roles}
    emails = {name: f"courses-{uid.hex}@example.com" for name, uid in ids.items()}
    digest = password_hash.hash(PASSWORD)

    with TestClient(app) as client:
        with app.state.db.begin() as connection:
            connection.execute(
                insert(users),
                [
                    {"id": ids[name], "email": emails[name], "password_hash": digest, "role": role}
                    for name, role in roles.items()
                ],
            )
        tokens = {}

        def act_as(name: str):
            client.cookies.clear()
            if name not in tokens:
                authentication = client.post(
                    "/api/v1/auth/login",
                    json={"email": emails[name], "password": PASSWORD},
                )
                assert authentication.status_code == 200
                tokens[name] = client.cookies.get(COOKIE_NAME)
            else:
                client.cookies.set(COOKIE_NAME, tokens[name], path=COOKIE_PATH)
            return client

        try:
            yield client, act_as, emails, ids
        finally:
            with app.state.db.begin() as connection:
                created = (
                    connection.execute(
                        select(course_changes.c.course_id).where(
                            course_changes.c.actor_id.in_(ids.values()),
                            course_changes.c.action == "created",
                        )
                    )
                    .scalars()
                    .all()
                )
                connection.execute(
                    delete(course_changes).where(course_changes.c.course_id.in_(created))
                )
                connection.execute(delete(courses).where(courses.c.id.in_(created)))
                connection.execute(delete(users).where(users.c.id.in_(ids.values())))


def create_course(client: TestClient, title: str) -> str:
    result = client.post(COURSES, json={"title": title, "description": "Course test"})
    assert result.status_code == 201
    assert result.json()["membership_role"] == "teacher"
    return result.json()["id"]


def test_course_matrix_membership_and_audit(sandbox):
    client, act_as, emails, ids = sandbox
    assert client.get(COURSES).status_code == 401
    act_as("a")
    main = create_course(client, "Architecture")
    other = create_course(client, "Databases")
    main_path = f"{COURSES}/{main}"
    other_path = f"{COURSES}/{other}"
    roster = f"{main_path}/members"
    assert client.patch(main_path, json={"title": "Architecture revised"}).status_code == 200
    assert client.patch(main_path, json={"title": "Architecture revised"}).status_code == 200
    assert client.get(main_path).json()["description"] == "Course test"
    body = {"email": emails["b"].upper()}
    added = client.post(roster, json=body)
    repeated = client.post(roster, json=body)
    assert (added.status_code, repeated.status_code) == (201, 200)
    assert added.json() == repeated.json()
    assert client.post(f"{other_path}/members", json={"email": emails["c"]}).status_code == 201
    assert client.post(roster, json={"email": emails["admin"]}).status_code == 403

    act_as("b")
    assert [item["id"] for item in client.get(COURSES).json()] == [main]
    assert client.get(main_path).json()["membership_role"] == "student"
    assert client.get(roster).status_code == 403
    assert client.patch(main_path, json={"title": "Denied"}).status_code == 403
    assert client.post(roster, json={"email": emails["c"]}).status_code == 403
    assert client.post(COURSES, json={"title": "Denied"}).status_code == 403

    act_as("c")
    assert [item["id"] for item in client.get(COURSES).json()] == [other]
    assert client.get(main_path).status_code == 404
    assert client.get(roster).status_code == 404
    assert client.delete(f"{roster}/{ids['b']}").status_code == 404

    act_as("admin")
    assert client.get(COURSES).json() == []
    assert client.get(main_path).status_code == 404
    assert client.post(COURSES, json={"title": "Denied"}).status_code == 403

    act_as("a")
    assert client.delete(f"{roster}/{ids['c']}").status_code == 204
    assert {item["email"] for item in client.get(f"{other_path}/members").json()} == {
        emails["a"],
        emails["c"],
    }
    assert client.delete(f"{roster}/{ids['b']}").status_code == 204
    assert client.delete(f"{roster}/{ids['b']}").status_code == 204
    act_as("b")
    assert client.get(main_path).status_code == 404
    assert client.get(COURSES).json() == []
    with app.state.db.connect() as connection:
        with pytest.raises(CourseNotFound):
            require_course_access(connection, ids["b"], UUID(main))
    act_as("a")
    assert client.post(roster, json={"email": emails["b"]}).status_code == 201
    act_as("b")
    assert client.get(main_path).status_code == 200
    with app.state.db.connect() as connection:
        changes = connection.execute(
            select(
                course_changes.c.action, course_changes.c.actor_id, course_changes.c.occurred_at
            ).where(course_changes.c.course_id == UUID(main))
        ).all()
        assert sorted(change.action for change in changes) == [
            "created",
            "member_added",
            "member_added",
            "member_removed",
            "updated",
        ]
        assert all(change.actor_id == ids["a"] and change.occurred_at.tzinfo for change in changes)
        assert (
            len(
                connection.execute(
                    select(course_members.c.user_id).where(course_members.c.course_id == UUID(main))
                ).all()
            )
            == 2
        )


def test_revoked_teacher_cannot_manage_and_last_teacher_is_protected(sandbox):
    client, act_as, emails, ids = sandbox
    act_as("a")
    course_id = create_course(client, "Transfer teaching")
    path = f"{COURSES}/{course_id}"
    assert client.delete(f"{path}/members/{ids['a']}").status_code == 409
    assert (
        client.post(f"{path}/members", json={"email": emails["other_teacher"]}).status_code == 201
    )
    act_as("other_teacher")
    assert client.delete(f"{path}/members/{ids['a']}").status_code == 204
    assert client.patch(path, json={"title": "Transferred"}).status_code == 200
    act_as("a")
    assert client.get(path).status_code == 404
    assert client.patch(path, json={"title": "Denied"}).status_code == 404
    assert client.post(f"{path}/members", json={"email": emails["b"]}).status_code == 404
