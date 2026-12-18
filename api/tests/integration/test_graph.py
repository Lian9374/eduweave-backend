import os
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy import func, update
from test_indexing import line, pdf_with_pages
from test_materials import PDF_HEADERS, materials_sandbox  # noqa: F401

from eduweave import graph, indexing, material_api
from eduweave.graph_models import revisions
from eduweave.indexing import build_index


def test_graph_review_scope_cycle_and_projection(materials_sandbox, monkeypatch):  # noqa: F811
    client, engine, store, sign_in, course = materials_sandbox
    real_neo4j = os.getenv("EDUWEAVE_TEST_NEO4J") == "1"
    if not real_neo4j:
        monkeypatch.delenv("NEO4J_URL", raising=False)
    for module in (indexing, material_api):
        monkeypatch.setattr(module, "PARSER", "graph-test-page-400-v1")
    path = f"/api/v1/courses/{course}/graphs"
    version = client.post(
        f"/api/v1/courses/{course}/materials?filename=source.pdf",
        headers=PDF_HEADERS,
        content=pdf_with_pages(line(b"Atomic commit database")),
    ).json()["id"]
    index_id = client.get(f"/api/v1/material-versions/{version}/index").json()["id"]
    build_index(engine, store, index_id)
    source_id = f"{index_id}:1:1"
    assert client.post(path, json={}).status_code == 201
    draft = f"{path}/1"
    payload = {
        "edit_version": 1,
        "chapters": [{"id": "db", "name": "Database"}],
        "concepts": [
            {"id": "atomic", "name": "Atomicity", "chapter_id": "db"},
            {"id": "commit", "name": "Commit", "chapter_id": "db"},
        ],
        "edges": [{"concept_id": "atomic", "prerequisite_id": "commit"}],
        "sources": [{"concept_id": "atomic", "chunk_id": source_id}],
    }
    cycle = payload["edges"] + [{"concept_id": "commit", "prerequisite_id": "atomic"}]
    assert (
        client.put(draft, json=dict(payload, edges=cycle)).json()["detail"] == "Prerequisite cycle"
    )
    assert (
        client.put(
            draft,
            json=dict(
                payload,
                sources=[
                    {
                        "concept_id": "atomic",
                        "chunk_id": "00000000-0000-0000-0000-000000000000:1:1",
                    },
                ],
            ),
        ).status_code
        == 404
    )

    def save(_):
        return client.put(draft, json=payload).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(save, range(2))) == [200, 409]
    assert client.post(draft + "/approve", json={"edit_version": 1}).status_code == 409
    sign_in("student")
    assert client.get(draft).status_code == 404
    assert client.post(path, json={}).status_code == 403
    sign_in("teacher")
    approved = client.post(draft + "/approve", json={"edit_version": 2}).json()
    assert approved["status"] == "approved" and approved["approved_by"]
    assert client.put(draft, json=dict(payload, edit_version=2)).status_code == 409
    assert client.post(path, json={"parent_revision": 1}).json()["graph_revision"] == 2
    revised = dict(payload, concepts=payload["concepts"] + [{"id": "retry", "name": "Retry"}])
    assert client.put(f"{path}/2", json=revised).status_code == 200
    assert client.post(f"{path}/2/approve", json={"edit_version": 2}).status_code == 200

    sign_in("student")
    for number, size in [(1, 2), (2, 3)]:
        response = client.get(f"{path}/{number}").json()
        assert len(response["graph"]["concepts"]) == size
        source = response["graph"]["sources"][0]
        assert source["page"] == 1 and source["version_id"] == version
        assert client.get(source["url"]).content.startswith(b"%PDF-")
        assert (
            client.get(source["url"].replace("concept_id=atomic", "concept_id=commit")).status_code
            == 404
        )
    sign_in("outsider")
    assert client.get(draft).status_code == 404
    assert client.get(source["url"]).status_code == 404
    sign_in("teacher")

    if real_neo4j:
        selector = {"course": str(course)}
        try:
            for number in (1, 1, 2, 2):
                assert client.post(f"{path}/{number}/rebuild").status_code == 200
            result = graph.neo4j(
                [
                    {
                        "statement": "MATCH (r:EduWeaveGraph {course_id:$course})-[:OWNS]->(n) "
                        "OPTIONAL MATCH (n)-[rel:EDUWEAVE_LINK]->() "
                        "RETURN r.revision, count(DISTINCT n), count(rel) "
                        "ORDER BY r.revision",
                        "parameters": selector,
                    }
                ]
            )
            assert [record["row"] for record in result[0]["data"]] == [[1, 4, 4], [2, 5, 4]]
            assert client.get(draft).json()["projection_status"] == "ready"
            with monkeypatch.context() as outage:
                outage.setenv("NEO4J_URL", "http://127.0.0.1:1")
                assert client.get(draft).json()["projection_status"] == "unavailable"
                assert client.post(draft + "/rebuild").status_code == 503
                assert client.get(draft).json()["graph"] == approved["graph"]
            assert client.post(draft + "/rebuild").status_code == 200
        finally:
            graph.neo4j(
                [
                    {
                        "statement": "MATCH (r:EduWeaveGraph {course_id:$course}) "
                        "OPTIONAL MATCH (r)-[:OWNS]->(n) DETACH DELETE n, r",
                        "parameters": selector,
                    }
                ]
            )
    else:
        assert client.post(draft + "/rebuild").status_code == 503
        assert client.get(draft).json()["graph"] == approved["graph"]
        projected = []

        def capture(row):
            projected.append((row.course_id, row.graph_revision))

        monkeypatch.setattr(graph, "project", capture)
        monkeypatch.setattr(graph, "projected_prerequisites", lambda *_: approved["graph"]["edges"])
        with engine.begin() as conn:
            conn.execute(
                update(revisions)
                .where(revisions.c.course_id == course)
                .values(projection_due=func.now())
            )
        graph.retry_projections(engine)
        assert sorted(projected) == [(course, 1), (course, 2)]
        assert client.get(draft).json()["projection_status"] == "ready"
