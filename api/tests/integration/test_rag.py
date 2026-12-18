from uuid import UUID

from sqlalchemy import delete, select, update
from test_indexing import line, pdf_with_pages
from test_materials import PDF_HEADERS, materials_sandbox  # noqa: F401

from eduweave import indexing, material_api, rag
from eduweave.course_models import course_changes, courses
from eduweave.index_models import jobs
from eduweave.indexing import build_index
from eduweave.material_models import material_versions, materials
from eduweave.object_store import S3ObjectStore


def test_preview_binding_permissions_and_citations(materials_sandbox, monkeypatch):  # noqa: F811
    client, engine, store, sign_in, course = materials_sandbox
    monkeypatch.delenv("RAG_MODEL", raising=False)
    for module in (indexing, material_api, rag):
        monkeypatch.setattr(module, "PARSER", "rag-test-page-400-v1")
    other = client.post("/api/v1/courses", json={"title": "Unbound course"}).json()["id"]

    def upload(course_id, content):
        response = client.post(
            f"/api/v1/courses/{course_id}/materials?filename=evidence.pdf",
            content=pdf_with_pages(line(content)),
            headers=PDF_HEADERS,
        )
        assert response.status_code == 201
        version_id = response.json()["id"]
        index_id = client.get(f"/api/v1/material-versions/{version_id}/index").json()["id"]
        build_index(engine, store, index_id)
        return version_id

    old = upload(course, b"Atomic commit database rollback version one")
    new = upload(course, b"Atomic commit database rollback version two")
    foreign = upload(other, b"Atomic commit database rollback foreign")
    path = f"/api/v1/courses/{course}/rag/preview"

    def ask(versions, mode="keyword", question="atomic commit database rollback"):
        return client.post(path, json={"question": question, "mode": mode, "version_ids": versions})

    try:
        assert ask([old, new]).status_code == 422
        assert ask([old, foreign]).status_code == 404
        for mode in ("keyword", "vector"):
            result = ask([old], mode).json()
            assert result["status"] == "answered"
            assert {c["version_id"] for c in result["candidates"]} == {old}
            source = result["sources"][0]
            assert source["version"] == 1 and source["page"] == 1
            assert client.get(source["url"]).content.startswith(b"%PDF-")
        assert ask([old], question="unrelated").json()["status"] == "insufficient"
        monkeypatch.setattr(
            rag,
            "generate",
            lambda _, hits: rag.Draft(
                status="answered",
                answer="unsupported",
                chunk_ids=[hits[0]["chunk_id"], "illegal"],
            ),
        )
        assert ask([old]).json()["sources"] == []
        assert ask([old]).json()["status"] == "insufficient"
        with engine.begin() as conn:
            conn.execute(
                update(jobs)
                .where(jobs.c.version_id == UUID(old))
                .values(embedding="different-embedding")
            )
        assert ask([old], "vector").json()["candidates"] == []
        sign_in("student")
        assert ask([old]).status_code == 403
        sign_in("outsider")
        assert ask([old]).status_code == 404
    finally:
        with engine.begin() as conn:
            ids = select(materials.c.id).where(materials.c.course_id == UUID(other))
            keys = conn.scalars(
                select(material_versions.c.object_key).where(
                    material_versions.c.material_id.in_(ids)
                )
            ).all()
            conn.execute(delete(material_versions).where(material_versions.c.material_id.in_(ids)))
            conn.execute(delete(materials).where(materials.c.course_id == UUID(other)))
            conn.execute(delete(course_changes).where(course_changes.c.course_id == UUID(other)))
            conn.execute(delete(courses).where(courses.c.id == UUID(other)))
        if isinstance(store, S3ObjectStore):
            for key in keys:
                store.client.delete_object(Bucket=store.bucket, Key=key)
