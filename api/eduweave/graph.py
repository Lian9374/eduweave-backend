import base64
import json
from datetime import UTC, datetime, timedelta
from os import environ
from urllib.request import Request, urlopen

from sqlalchemy import func, select, update

from eduweave.course_permissions import CourseNotFound
from eduweave.graph_models import revisions


class ProjectionUnavailable(RuntimeError):
    pass


def snapshot(conn, course_id, revision, *, teacher):
    query = select(revisions).where(
        revisions.c.course_id == course_id,
        revisions.c.graph_revision == revision,
    )
    if not teacher:
        query = query.where(revisions.c.status == "approved")
    row = conn.execute(query).mappings().one_or_none()
    if row is None:
        raise CourseNotFound
    return row


def neo4j(statements):
    endpoint = environ.get("NEO4J_URL")
    if not endpoint:
        raise ProjectionUnavailable
    credentials = "neo4j:" + environ.get("NEO4J_PASSWORD", "")
    encoded = base64.b64encode(credentials.encode()).decode()
    request = Request(
        endpoint.rstrip("/") + "/db/neo4j/tx/commit",
        data=json.dumps({"statements": statements}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Basic {encoded}"},
    )
    try:
        with urlopen(request, timeout=3) as response:
            result = json.load(response)
        if result["errors"]:
            raise ProjectionUnavailable
        return result["results"]
    except (OSError, ValueError, KeyError) as error:
        raise ProjectionUnavailable from error


def project(row):
    course_id = str(row["course_id"])
    graph = row["graph"]
    scope = {"course_id": course_id, "revision": row["graph_revision"]}
    nodes = []
    edges = []
    for chapter in graph["chapters"]:
        nodes.append({"id": "chapter:" + chapter["id"], "kind": "chapter", "name": chapter["name"]})
    for concept in graph["concepts"]:
        cid = "concept:" + concept["id"]
        nodes.append({"id": cid, "kind": "concept", "name": concept["name"]})
        if concept["chapter_id"]:
            edges.append({"a": "chapter:" + concept["chapter_id"], "b": cid, "kind": "contains"})
    for source in graph["sources"]:
        sid = "source:" + source["concept_id"] + ":" + source["chunk_id"]
        nodes.append({"id": sid, "kind": "source", "name": source["filename"]})
        edges.append({"a": "concept:" + source["concept_id"], "b": sid, "kind": "cites"})
    for edge in graph["edges"]:
        edges.append(
            {
                "a": "concept:" + edge["concept_id"],
                "b": "concept:" + edge["prerequisite_id"],
                "kind": "requires",
            }
        )

    root = "MATCH (r:EduWeaveGraph {course_id:$course_id, revision:$revision}) "
    neo4j(
        [
            {
                "statement": "CREATE CONSTRAINT eduweave_graph_scope IF NOT EXISTS "
                "FOR (r:EduWeaveGraph) REQUIRE (r.course_id, r.revision) IS UNIQUE"
            }
        ]
    )
    neo4j(
        [
            {
                "statement": "MERGE (r:EduWeaveGraph {course_id:$course_id, revision:$revision}) "
                "SET r.revision = $revision",
                "parameters": scope,
            },
            {"statement": root + "MATCH (r)-[:OWNS]->(n) DETACH DELETE n", "parameters": scope},
            {
                "statement": root + "UNWIND $nodes AS item "
                "CREATE (r)-[:OWNS]->(:EduWeaveGraphItem {id:item.id, "
                "kind:item.kind, name:item.name})",
                "parameters": dict(scope, nodes=nodes),
            },
            {
                "statement": root + "UNWIND $edges AS item "
                "MATCH (r)-[:OWNS]->(a {id:item.a}), (r)-[:OWNS]->(b {id:item.b}) "
                "CREATE (a)-[:EDUWEAVE_LINK {kind:item.kind}]->(b)",
                "parameters": dict(scope, edges=edges),
            },
        ]
    )


def projected_prerequisites(course_id, revision):
    try:
        results = neo4j(
            [
                {
                    "statement": "MATCH (r:EduWeaveGraph "
                    "{course_id:$course_id, revision:$revision}) "
                    "OPTIONAL MATCH (r)-[:OWNS]->(a)-[:EDUWEAVE_LINK {kind:'requires'}]->"
                    "(b)<-[:OWNS]-(r) "
                    "RETURN r.revision, collect([a.id, b.id])",
                    "parameters": {"course_id": str(course_id), "revision": revision},
                }
            ]
        )
        records = results[0]["data"]
        if records:
            return [
                {
                    "concept_id": start.removeprefix("concept:"),
                    "prerequisite_id": end.removeprefix("concept:"),
                }
                for start, end in records[0]["row"][1]
                if start is not None and end is not None
            ]
    except (ProjectionUnavailable, KeyError, IndexError, TypeError):
        return None
    return None


def rebuild(engine, course_id, revision):
    selector = (
        revisions.c.course_id == course_id,
        revisions.c.graph_revision == revision,
        revisions.c.status == "approved",
    )
    with engine.begin() as conn:
        row = conn.execute(select(revisions).where(*selector).with_for_update()).mappings().one()
        try:
            project(row)
        except ProjectionUnavailable:
            status = "failed"
        else:
            status = "ready"
        conn.execute(
            update(revisions)
            .where(*selector)
            .values(
                projection_status=status,
                projection_due=datetime.now(UTC) + timedelta(seconds=30),
            )
        )
    return status


def retry_projections(engine):
    with engine.connect() as conn:
        pending = conn.execute(
            select(revisions.c.course_id, revisions.c.graph_revision)
            .where(
                revisions.c.status == "approved",
                revisions.c.projection_status.in_(["pending", "failed"]),
                revisions.c.projection_due <= func.now(),
            )
            .order_by(revisions.c.projection_due)
            .limit(10)
        ).all()
    for course_id, revision in pending:
        rebuild(engine, course_id, revision)
