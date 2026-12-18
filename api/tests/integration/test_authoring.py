from concurrent.futures import ThreadPoolExecutor
from uuid import UUID

import pytest
from sqlalchemy import delete, func, select, text
from test_indexing import line, pdf_with_pages
from test_materials import PDF_HEADERS, materials_sandbox  # noqa: F401

from eduweave import authoring, indexing, material_api, rag, workflow_engine
from eduweave.course_models import course_changes
from eduweave.publication_models import published, versions
from eduweave.workflow_models import approvals, runs


@pytest.fixture
def lab(materials_sandbox, monkeypatch):  # noqa: F811
    client, engine, store, sign_in, course = materials_sandbox
    monkeypatch.setenv("WORKFLOW_DEMO_ENABLED", "true")
    for module in (indexing, material_api, rag):
        monkeypatch.setattr(module, "PARSER", "authoring-test-page-v1")
    prefix = f"/api/v1/courses/{course}"
    ids = []
    for text_bytes in (
        b"Atomic database transaction commit and rollback",
        b"Atomic database transaction from the second edition",
    ):
        version = client.post(
            prefix + "/materials?filename=transactions.pdf",
            content=pdf_with_pages(line(text_bytes)),
            headers=PDF_HEADERS,
        ).json()["id"]
        index = client.get(f"/api/v1/material-versions/{version}/index").json()["id"]
        assert indexing.build_index(engine, store, index) == "ready"
        ids.append(version)

    def start(graph_revision=None):
        result = client.post(
            prefix + "/authoring-runs",
            json={
                "objective": "Explain atomic database commit and rollback",
                "material_version_ids": [ids[0]],
                "fixture": True,
                "graph_revision": graph_revision,
            },
        )
        assert result.status_code == 201, result.text
        run_id = UUID(result.json()["run_id"])
        workflow_engine.execute(engine, run_id)
        path = prefix + f"/runs/{run_id}"
        row = client.get(path).json()
        assert row["status"] == "WAITING_FOR_APPROVAL", row
        return run_id, path, row

    try:
        yield client, engine, sign_in, course, prefix, ids, start
    finally:
        with engine.begin() as conn:
            threads = [
                str(i)
                for i in conn.scalars(
                    select(runs.c.id).where(
                        runs.c.course_id == course,
                    )
                )
            ]
            for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
                conn.execute(
                    text(f"DELETE FROM workflow_checkpoint.{table} WHERE thread_id=ANY(:ids)"),
                    {"ids": threads},
                )
            conn.execute(delete(course_changes).where(course_changes.c.course_id == course))


def request_body(row, action="approve"):
    return {
        "state_version": row["state_version"],
        "draft_revision": row["draft_revision"],
        "action": action,
    }


def test_published_student_scope_and_concurrent_approval(lab):
    client, engine, sign_in, course, prefix, ids, start = lab
    run_id, path, row = start()
    second_id, second_path, second_row = start()
    assert row["draft_revision"] == 2 and row["trace_mode"] == "fixture"
    artifacts = {a["node_key"]: a["payload"] for a in row["artifacts"]}
    before, after = artifacts["draft:1"], artifacts["draft:2"]
    assert before["result"]["sections"][1] == after["result"]["sections"][1]
    assert after["diff"]["modified_sections"] == [
        {"section_id": "section-1", "fields": ["outline"]}
    ]
    issue = artifacts["review:1"]["result"]["issues"][0]
    assert issue["section_id"] == "section-1" and issue["chunk_ids"]
    assert artifacts["review:2"]["result"]["verdict"] == "pass"
    sign_in("student")
    assert client.get(prefix + "/published").status_code == 404
    assert client.get(path).status_code == 403
    assert client.post(path + "/approval", json=request_body(row)).status_code == 403
    sign_in("teacher")
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(
            pool.map(
                lambda _: client.post(path + "/approval", json=request_body(row)).status_code,
                range(2),
            )
        )
    assert sorted(outcomes) == [200, 409]
    workflow_engine.execute(engine, run_id)
    workflow_engine.execute(engine, run_id)
    assert client.get(path).json()["status"] == "COMPLETED"
    assert client.post(path + "/approval", json=request_body(row)).status_code == 409
    assert client.post(second_path + "/approval", json=request_body(second_row)).status_code == 409
    assert second_id != run_id
    with engine.connect() as conn:
        for table, filter_ in (
            (versions, versions.c.course_id == course),
            (approvals, approvals.c.run_id == run_id),
            (course_changes, course_changes.c.course_id == course),
        ):
            assert conn.scalar(select(func.count()).select_from(table).where(filter_)) == 1
        assert (
            conn.scalar(select(published.c.version_number).where(published.c.course_id == course))
            == 1
        )
    sign_in("student")
    v1 = client.get(prefix + "/published").json()
    assert v1["version"] == 1 and v1["draft_revision"] == 2
    assert v1["material_version_ids"] == [ids[0]]
    assert "correct_index" not in v1["draft"]["sections"][0]["practices"][0]
    assert client.get(v1["evidence"][0]["url"]).content.startswith(b"%PDF-")
    unbound = prefix + f"/versions/1/materials/{ids[1]}/preview"
    assert client.get(unbound).status_code == 404
    sign_in("outsider")
    assert client.get(prefix + "/published").status_code == 404
    assert client.get(v1["evidence"][0]["url"]).status_code == 404


@pytest.mark.parametrize("cancel", [False, True])
def test_teacher_edit_invalidates_old_approval(lab, cancel):
    client, engine, _, _, prefix, _, start = lab
    run_id, path, row = start()
    draft = next(a["payload"]["result"] for a in row["artifacts"] if a["node_key"] == "draft:2")
    draft["sections"][0]["title"] = "Teacher's revision"
    response = client.patch(
        prefix + f"/authoring-runs/{run_id}/draft",
        json={
            "state_version": row["state_version"],
            "draft_revision": 2,
            "draft": draft,
        },
    )
    assert response.status_code == 200
    edited = response.json()
    assert edited["draft_revision"] == 3
    assert (
        client.post(
            path + "/approval",
            json={
                **request_body(row),
                "state_version": edited["state_version"],
            },
        ).status_code
        == 409
    )
    if cancel:
        assert (
            client.post(
                path + "/cancel",
                json={
                    "state_version": edited["state_version"],
                },
            ).status_code
            == 200
        )
        assert client.post(path + "/approval", json=request_body(edited)).status_code == 409
        workflow_engine.execute(engine, run_id)
        assert client.get(path).json()["status"] == "CANCELLED"
        assert client.get(prefix + "/published").status_code == 404
    else:
        assert client.post(path + "/approval", json=request_body(edited)).status_code == 200
        workflow_engine.execute(engine, run_id)
        v1 = client.get(prefix + "/published").json()
        assert v1["draft_revision"] == 3
        assert v1["draft"]["sections"][0]["title"] == "Teacher's revision"


def test_automatic_rework_stops_after_two_rounds(lab, monkeypatch):
    client, _, _, _, prefix, _, start = lab
    fixture = authoring.RevisionFixture
    monkeypatch.setattr(authoring, "RevisionFixture", lambda rev: fixture(rev, required_rounds=5))
    _, path, row = start()
    assert row["draft_revision"] == 3
    artifacts = {a["node_key"]: a["payload"] for a in row["artifacts"]}
    assert "draft:4" not in artifacts
    assert artifacts["review:3"]["result"]["verdict"] == "revise"
    assert (
        client.post(path + "/approval", json=request_body(row, action="reject")).status_code == 200
    )
    assert client.get(prefix + "/published").status_code == 404
