from hashlib import sha256
from io import BytesIO
from uuid import UUID, uuid4

import pytest
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from sqlalchemy import func, select, update
from test_materials import PDF_HEADERS, materials_sandbox  # noqa: F401

from eduweave import indexing, material_api, worker
from eduweave.index_models import chunks, jobs
from eduweave.indexing import build_index, fake_embedding, search_chunks


def pdf_with_pages(*contents):
    writer = PdfWriter()
    for content in contents:
        page = writer.add_blank_page(200, 200)
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        page["/Resources"][NameObject("/Font")] = DictionaryObject({NameObject("/F"): font})
        stream = DecodedStreamObject()
        stream.set_data(content)
        page[NameObject("/Contents")] = writer._add_object(stream)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


def line(text):
    return b"BT /F 10 Tf (" + text + b") Tj ET"


@pytest.fixture(autouse=True)
def isolated_parser(monkeypatch):
    # This test drives deliveries manually, independently of the Compose scheduler.
    for module in (indexing, material_api):
        monkeypatch.setattr(module, "PARSER", "test-page-400-v1")


def test_index_retries_visibility_and_version_isolation(materials_sandbox, monkeypatch):  # noqa: F811
    client, engine, store, sign_in, course_id = materials_sandbox

    upload = f"/api/v1/courses/{course_id}/materials?filename=test.pdf"
    first = pdf_with_pages(line(b"alpha " * 90), line(b"beta"), b"")
    version = UUID(client.post(upload, content=first, headers=PDF_HEADERS).json()["id"])
    route = f"/api/v1/material-versions/{version}/index"
    index_id = client.get(route).json()["id"]

    def fail_on_beta(content):
        if content == "beta":
            raise ValueError("test embedding failure")
        return fake_embedding(content)

    # Three failed deliveries exhaust the budget.
    for expected in ["pending", "pending", "failed"]:
        assert build_index(engine, store, index_id, fail_on_beta) == expected
        with engine.begin() as conn:
            assert not search_chunks(conn, course_id, version, "alpha")
    assert client.get(route).json()["pages"][1]["status"] == "failed"
    sign_in("outsider")
    assert client.get(route).status_code == client.post(route + "/retry").status_code == 404
    sign_in("teacher")
    assert client.post(route + "/retry").status_code == 200
    assert build_index(engine, store, index_id) == "ready"
    build_index(engine, store, index_id)
    assert [(p["status"], p["chunks"]) for p in client.get(route).json()["pages"]] == [
        ("ready", 2),
        ("ready", 1),
        ("blank", 0),
    ]
    second = pdf_with_pages(line(b"new evidence"), b"BI /W 1 /H 1 /BPC 8 /CS /G ID \x80 EI")
    other = UUID(client.post(upload, content=second, headers=PDF_HEADERS).json()["id"])
    other_route = f"/api/v1/material-versions/{other}/index"
    other_id = client.get(other_route).json()["id"]
    assert build_index(engine, store, other_id) == "partial"
    assert client.get(other_route).json()["pages"][1]["status"] == "no_text"
    with engine.connect() as conn:
        assert not search_chunks(conn, course_id, other, "new")
        assert not search_chunks(conn, uuid4(), version, "alpha")
        hits = search_chunks(conn, course_id, version, "beta")
        assert hits[0]["page"] == 2 and len(hits) == 3
        assert (
            conn.scalar(
                select(func.count()).select_from(chunks).where(chunks.c.index_id == index_id)
            )
            == 3
        )
    # Selecting a new embedding configuration hides the old vectors immediately.
    for module in (indexing, material_api):
        monkeypatch.setattr(module, "EMBEDDING", "fixture-model-128-v2")
    assert client.get(route).json()["status"] == "unbuilt"
    assert client.post(route + "/retry").status_code == 200
    replacement = client.get(route).json()["id"]
    assert replacement != index_id
    with engine.connect() as conn:
        assert not search_chunks(conn, course_id, version, "beta")
    assert build_index(engine, store, replacement, fake_embedding) == "ready"
    with engine.connect() as conn:
        assert len(search_chunks(conn, course_id, version, "beta")) == 3
        assert conn.scalar(select(jobs.c.status).where(jobs.c.id == index_id)) == "ready"


def test_publish_failure_can_be_redelivered(materials_sandbox, monkeypatch):  # noqa: F811
    client, engine, _, _, course_id = materials_sandbox
    result = client.post(
        f"/api/v1/courses/{course_id}/materials?filename=dispatch.pdf",
        content=pdf_with_pages(line(b"alpha")),
        headers=PDF_HEADERS,
    )
    version = result.json()["id"]
    index_id = client.get(f"/api/v1/material-versions/{version}/index").json()["id"]
    monkeypatch.setattr(worker, "PARSER", indexing.PARSER)
    deliveries = []

    def offline(**kwargs):
        raise ConnectionError("test broker offline")

    monkeypatch.setattr(worker.process, "apply_async", offline)
    with pytest.raises(ConnectionError):
        worker.dispatch.run()
    monkeypatch.setattr(worker.process, "apply_async", lambda args, **kw: deliveries.extend(args))
    worker.dispatch.run()
    assert deliveries == [index_id]


def test_corrupt_pdf_records_parse_failure(materials_sandbox, monkeypatch):  # noqa: F811
    client, engine, store, _, course_id = materials_sandbox
    data = pdf_with_pages(line(b"placeholder"))
    result = client.post(
        f"/api/v1/courses/{course_id}/materials?filename=parse.pdf",
        content=data,
        headers=PDF_HEADERS,
    )
    version = result.json()["id"]
    route = f"/api/v1/material-versions/{version}/index"
    index_id = client.get(route).json()["id"]
    from eduweave.material_models import material_versions
    from eduweave.object_store import ObjectContent

    bad = b"%PDF-1.7 damaged"
    monkeypatch.setattr(store, "open", lambda *_: ObjectContent(BytesIO(bad), len(bad), None))
    with engine.begin() as conn:
        conn.execute(
            update(material_versions)
            .where(material_versions.c.id == version)
            .values(sha256=sha256(bad).hexdigest())
        )
    assert build_index(engine, store, index_id) == "pending"
    result = client.get(route).json()
    assert result["error"] == "PdfReadError"
    assert result["pages"][0]["chunks"] == 0
