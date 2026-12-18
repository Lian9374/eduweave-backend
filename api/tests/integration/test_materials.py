import os
from hashlib import sha256
from io import BytesIO
from uuid import uuid4

import boto3
import pytest
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import ClientError
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from sqlalchemy import delete, event, insert, select
from sqlalchemy.exc import OperationalError

from eduweave.course_models import course_members, courses
from eduweave.identity import password_hash, users
from eduweave.main import app
from eduweave.material_api import MAX_PDF_BYTES
from eduweave.material_models import material_versions, materials
from eduweave.object_store import ObjectContent, ObjectStoreUnavailable, S3ObjectStore

PASSWORD = "local-material-test-password"
PDF_HEADERS = {"Content-Type": "application/pdf"}


class FakeStore:
    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.fail = False

    def put(self, key, data, digest):
        if self.fail:
            raise ObjectStoreUnavailable
        assert sha256(data).hexdigest() == digest
        assert self.objects.setdefault(key, data) == data

    def open(self, key, byte_range):
        data = self.objects[key]
        if byte_range == "bytes=0-4":
            return ObjectContent(BytesIO(data[:5]), 5, f"bytes 0-4/{len(data)}")
        return ObjectContent(BytesIO(data), len(data), None)


def make_pdf(pages):
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=100, height=100)
    stream = BytesIO()
    writer.write(stream)
    return stream.getvalue()


@pytest.fixture(params=["fake", "minio"])
def materials_sandbox(request, monkeypatch):
    database_url = os.getenv("EDUWEAVE_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Set EDUWEAVE_TEST_DATABASE_URL to a migrated isolated database")
    if request.param == "minio" and os.getenv("EDUWEAVE_TEST_S3") != "1":
        pytest.skip("Set EDUWEAVE_TEST_S3=1 for the isolated MinIO service")
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("AUTH_COOKIE_SECURE", "false")
    course_id = uuid4()
    actors = {name: uuid4() for name in ("teacher", "student", "outsider")}
    emails = {name: f"materials-{uid.hex}@example.com" for name, uid in actors.items()}
    digest = password_hash.hash(PASSWORD)

    with TestClient(app) as client:
        engine = app.state.db
        production_store = app.state.object_store
        store = FakeStore() if request.param == "fake" else production_store
        assert store is not None
        app.state.object_store = store
        with engine.begin() as connection:
            connection.execute(
                insert(users),
                [
                    {
                        "id": uid,
                        "email": emails[name],
                        "password_hash": digest,
                        "role": "teacher" if name == "teacher" else "student",
                    }
                    for name, uid in actors.items()
                ],
            )
            connection.execute(
                insert(courses).values(id=course_id, title="PDF test", description="")
            )
            connection.execute(
                insert(course_members),
                [
                    {"course_id": course_id, "user_id": actors[name], "role": name}
                    for name in ("teacher", "student")
                ],
            )

        def sign_in(name):
            client.cookies.clear()
            assert (
                client.post(
                    "/api/v1/auth/login",
                    json={"email": emails[name], "password": PASSWORD},
                ).status_code
                == 200
            )

        sign_in("teacher")
        try:
            yield client, engine, store, sign_in, course_id
        finally:
            with engine.begin() as connection:
                ids = select(materials.c.id).where(materials.c.course_id == course_id)
                keys = (
                    connection.execute(
                        select(material_versions.c.object_key).where(
                            material_versions.c.material_id.in_(ids)
                        )
                    )
                    .scalars()
                    .all()
                )
                connection.execute(
                    delete(material_versions).where(material_versions.c.material_id.in_(ids))
                )
                connection.execute(delete(materials).where(materials.c.course_id == course_id))
                connection.execute(delete(courses).where(courses.c.id == course_id))
                connection.execute(delete(users).where(users.c.id.in_(actors.values())))
            if isinstance(store, S3ObjectStore):
                for key in keys:
                    store.client.delete_object(Bucket=store.bucket, Key=key)


def rows_for(engine, course_id):
    with engine.connect() as connection:
        return (
            connection.execute(
                select(material_versions)
                .join(materials, materials.c.id == material_versions.c.material_id)
                .where(materials.c.course_id == course_id)
                .order_by(material_versions.c.version)
            )
            .mappings()
            .all()
        )


def object_exists(store, key):
    if isinstance(store, FakeStore):
        return key in store.objects
    try:
        store.client.head_object(Bucket=store.bucket, Key=key)
    except ClientError as error:
        assert error.response["ResponseMetadata"]["HTTPStatusCode"] == 404
        return False
    return True


def test_versions_are_immutable_and_authorization_uses_course(materials_sandbox):
    client, engine, store, sign_in, course_id = materials_sandbox
    upload = f"/api/v1/courses/{course_id}/materials?filename=lecture.pdf"
    first_bytes, next_bytes = make_pdf(1), make_pdf(2)
    first = client.post(upload, content=first_bytes, headers=PDF_HEADERS)
    second = client.post(upload, content=next_bytes, headers=PDF_HEADERS)
    retry = client.post(upload, content=next_bytes, headers=PDF_HEADERS)
    assert (first.status_code, second.status_code, retry.status_code) == (201, 201, 200)
    first, second = first.json(), second.json()
    assert (first["page_count"], second["page_count"]) == (1, 2)
    assert (first["version"], second["version"]) == (1, 2)
    assert first["material_id"] == second["material_id"]
    assert retry.json() == second
    assert "object_key" not in first
    old_preview = f"/api/v1/material-versions/{first['id']}/preview"
    new_preview = f"/api/v1/material-versions/{second['id']}/preview"
    assert client.get(old_preview).content == first_bytes
    assert client.get(new_preview).content == next_bytes
    partial = client.get(old_preview, headers={"Range": "bytes=0-4"})
    assert partial.status_code == 206
    assert partial.content == b"%PDF-"
    assert partial.headers["content-range"] == f"bytes 0-4/{len(first_bytes)}"
    assert client.get(old_preview, headers={"Range": "bytes=-"}).status_code == 416
    rows = rows_for(engine, course_id)
    assert rows[0]["object_key"] != rows[1]["object_key"]
    if isinstance(store, S3ObjectStore):
        anonymous = boto3.client(
            "s3",
            endpoint_url=store.client.meta.endpoint_url,
            config=Config(signature_version=UNSIGNED, s3={"addressing_style": "path"}),
        )
        try:
            with pytest.raises(ClientError) as error:
                anonymous.get_object(Bucket=store.bucket, Key=rows[0]["object_key"])
            assert error.value.response["ResponseMetadata"]["HTTPStatusCode"] == 403
        finally:
            anonymous.close()

    detail = f"/api/v1/materials/{first['material_id']}"
    assert [row["id"] for row in client.get(detail).json()["versions"]] == [
        second["id"],
        first["id"],
    ]
    sign_in("student")
    assert client.get(old_preview).status_code == 403
    assert client.post(upload, content=first_bytes, headers=PDF_HEADERS).status_code == 403
    sign_in("outsider")
    assert client.get(detail).status_code == 404
    assert client.get(old_preview).status_code == 404
    assert client.get(old_preview.removesuffix("/preview")).status_code == 404


@pytest.mark.parametrize("failure_point", ["object_write", "metadata_finalize"])
def test_upload_failure_stays_hidden_and_can_resume(materials_sandbox, failure_point):
    client, engine, store, _, course_id = materials_sandbox
    route = f"/api/v1/courses/{course_id}/materials"
    upload = route + "?filename=retry.pdf"
    data = make_pdf(1)

    def reject_finalize(_conn, _cursor, statement, parameters, _context, _executemany):
        if statement.startswith("UPDATE material_versions SET status="):
            raise OperationalError(
                statement, parameters, RuntimeError("Injected finalization failure")
            )

    if failure_point == "metadata_finalize":
        event.listen(engine, "before_cursor_execute", reject_finalize)
    elif isinstance(store, FakeStore):
        store.fail = True
    else:
        app.state.object_store = S3ObjectStore(store.client, f"missing-{uuid4().hex}")
    try:
        failed = client.post(upload, content=data, headers=PDF_HEADERS)
        assert failed.status_code == 503
    finally:
        if failure_point == "metadata_finalize":
            event.remove(engine, "before_cursor_execute", reject_finalize)
        elif isinstance(store, FakeStore):
            store.fail = False
        app.state.object_store = store

    [pending] = rows_for(engine, course_id)
    assert pending["status"] == "pending"
    assert object_exists(store, pending["object_key"]) == (failure_point == "metadata_finalize")
    assert client.get(route).json() == []
    assert client.get(f"/api/v1/materials/{pending['material_id']}").status_code == 404
    preview = f"/api/v1/material-versions/{pending['id']}/preview"
    assert client.get(preview).status_code == 404

    recovered = client.post(upload, content=data, headers=PDF_HEADERS)
    assert recovered.status_code == 201
    assert recovered.json()["id"] == str(pending["id"])
    assert client.get(preview).content == data
    [ready] = rows_for(engine, course_id)
    assert ready["object_key"] == pending["object_key"]
    assert ready["status"] == "ready"


def test_invalid_upload_does_not_reserve_a_version(materials_sandbox):
    client, engine, _, _, course_id = materials_sandbox
    path = f"/api/v1/courses/{course_id}/materials"
    upload = path + "?filename=invalid.pdf"
    assert client.post(upload, content=make_pdf(1)).status_code == 415
    assert client.post(upload, content=b"%PDF-1.7", headers=PDF_HEADERS).status_code == 422
    assert (
        client.post(upload, content=b"x" * (MAX_PDF_BYTES + 1), headers=PDF_HEADERS).status_code
        == 413
    )
    assert (
        client.post(
            path, params={"filename": "../invalid.pdf"}, content=make_pdf(1), headers=PDF_HEADERS
        ).status_code
        == 422
    )
    assert rows_for(engine, course_id) == []
