from collections import defaultdict, deque
from typing import Annotated
from urllib.parse import urlencode
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, insert, select, tuple_, update

from eduweave import graph
from eduweave.auth import same_origin_write
from eduweave.course_api import Actor
from eduweave.course_permissions import CourseNotFound, lock_managed_course, require_course_access
from eduweave.graph import snapshot
from eduweave.graph_models import revisions
from eduweave.index_models import chunks, jobs
from eduweave.material_api import stream_pdf
from eduweave.material_models import material_versions, materials

router = APIRouter(prefix="/api/v1/courses/{course_id}/graphs", tags=["course graphs"])
writes = [Depends(same_origin_write)]
Key = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,64}$")]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Chapter(Strict):
    id: Key
    name: Name


class Concept(Chapter):
    chapter_id: Key | None = None


class Edge(Strict):
    concept_id: Key
    prerequisite_id: Key


class Source(Strict):
    concept_id: Key
    chunk_id: str = Field(min_length=1, max_length=90)


class Edit(Strict):
    edit_version: int = Field(ge=1)
    chapters: list[Chapter] = Field(max_length=100)
    concepts: list[Concept] = Field(max_length=300)
    edges: list[Edge] = Field(max_length=1000)
    sources: list[Source] = Field(max_length=300)


class Create(Strict):
    parent_revision: int | None = Field(default=None, ge=1)


class Approve(Strict):
    edit_version: int = Field(ge=1)


def validate_graph(body):
    chapters = {c.id for c in body.chapters}
    concepts = {c.id for c in body.concepts}
    if len(chapters) != len(body.chapters) or len(concepts) != len(body.concepts):
        raise HTTPException(422, "Duplicate chapter or concept ID")
    if any(c.chapter_id is not None and c.chapter_id not in chapters for c in body.concepts):
        raise HTTPException(422, "Unknown chapter")
    edges = {(edge.concept_id, edge.prerequisite_id) for edge in body.edges}
    if len(edges) != len(body.edges):
        raise HTTPException(422, "Duplicate prerequisite")
    indegree = dict.fromkeys(concepts, 0)
    following = defaultdict(list)
    for target, required in edges:
        if target not in concepts or required not in concepts:
            raise HTTPException(422, "Prerequisite endpoints must belong to this revision")
        indegree[target] += 1
        following[required].append(target)
    ready = deque(c for c, degree in indegree.items() if degree == 0)
    visited = 0
    while ready:
        visited += 1
        for target in following[ready.popleft()]:
            indegree[target] -= 1
            if indegree[target] == 0:
                ready.append(target)
    if visited != len(concepts):
        raise HTTPException(422, "Prerequisite cycle")
    keys = {(s.concept_id, s.chunk_id) for s in body.sources}
    if len(keys) != len(body.sources) or any(cid not in concepts for cid, _ in keys):
        raise HTTPException(422, "Duplicate source or unknown concept")


def resolve_sources(conn, course_id, sources, previous):
    saved = {(s["concept_id"], s["chunk_id"]): s for s in previous}
    wanted = {}
    for source in sources:
        key = (source.concept_id, source.chunk_id)
        if key in saved:
            continue
        try:
            index, page, ordinal = source.chunk_id.split(":")
            identity = (UUID(index), int(page), int(ordinal))
            if min(identity[1:]) < 1 or max(identity[1:]) >= 2**31:
                raise ValueError
            if source.chunk_id != f"{identity[0]}:{identity[1]}:{identity[2]}":
                raise ValueError
        except ValueError as error:
            raise HTTPException(422, "Invalid source chunk ID") from error
        wanted[key] = identity
    if wanted:
        rows = conn.execute(
            select(
                chunks.c.index_id,
                chunks.c.page,
                chunks.c.ordinal,
                chunks.c.content,
                jobs.c.version_id,
                materials.c.filename,
                material_versions.c.version,
            )
            .select_from(
                chunks.join(jobs, chunks.c.index_id == jobs.c.id)
                .join(material_versions)
                .join(materials)
            )
            .where(
                materials.c.course_id == course_id,
                material_versions.c.status == "ready",
                jobs.c.status == "ready",
                tuple_(chunks.c.index_id, chunks.c.page, chunks.c.ordinal).in_(
                    set(wanted.values())
                ),
            )
        ).mappings()
        by_id = {(row.index_id, row.page, row.ordinal): row for row in rows}
        for key, identity in wanted.items():
            if identity not in by_id:
                raise CourseNotFound
            row = by_id[identity]
            saved[key] = {
                "concept_id": key[0],
                "chunk_id": key[1],
                "version_id": str(row.version_id),
                "version": row.version,
                "filename": row.filename,
                "page": row.page,
                "quote": row.content,
            }
    return [saved[s.concept_id, s.chunk_id] for s in sources]


def view(row):
    prefix = f"/api/v1/courses/{row.course_id}/graphs/{row.graph_revision}/source"
    payload = dict(row)
    payload["graph"] = dict(
        row.graph,
        sources=[
            dict(
                source,
                url=f"{prefix}?{
                    urlencode({'concept_id': source['concept_id'], 'chunk_id': source['chunk_id']})
                }"
                f"#page={source['page']}",
            )
            for source in row.graph["sources"]
        ],
    )
    return payload


def require_editable(row, expected):
    if row.status != "draft" or row.edit_version != expected:
        raise HTTPException(409, "Revision is approved or has changed. Reload the draft.")


@router.get("")
def list_graphs(course_id: UUID, request: Request, actor: Actor):
    with request.app.state.db.connect() as conn:
        course = require_course_access(conn, actor.id, course_id)
        query = select(revisions.c.graph_revision, revisions.c.status, revisions.c.edit_version)
        query = query.where(revisions.c.course_id == course_id)
        if course.membership_role != "teacher":
            query = query.where(revisions.c.status == "approved")
        return [
            dict(row)
            for row in conn.execute(query.order_by(revisions.c.graph_revision.desc())).mappings()
        ]


@router.post("", status_code=201, dependencies=writes)
def create_graph(course_id: UUID, body: Create, request: Request, actor: Actor):
    with request.app.state.db.begin() as conn:
        lock_managed_course(conn, actor.id, course_id)
        number = (
            conn.scalar(
                select(func.max(revisions.c.graph_revision)).where(
                    revisions.c.course_id == course_id,
                )
            )
            or 0
        )
        payload = {"chapters": [], "concepts": [], "edges": [], "sources": []}
        if body.parent_revision is not None:
            payload = snapshot(conn, course_id, body.parent_revision, teacher=True).graph
        row = (
            conn.execute(
                insert(revisions)
                .values(
                    course_id=course_id,
                    graph_revision=number + 1,
                    edit_version=1,
                    status="draft",
                    graph=payload,
                    edited_by=actor.id,
                    projection_status="unapproved",
                )
                .returning(revisions)
            )
            .mappings()
            .one()
        )
        return view(row)


@router.get("/{revision}")
def get_graph(course_id: UUID, revision: int, request: Request, actor: Actor):
    with request.app.state.db.connect() as conn:
        course = require_course_access(conn, actor.id, course_id)
        row = snapshot(conn, course_id, revision, teacher=course.membership_role == "teacher")
    result = view(row)
    if row.projection_status == "ready":
        projected = graph.projected_prerequisites(course_id, revision)
        authority = {(e["concept_id"], e["prerequisite_id"]) for e in row.graph["edges"]}
        if projected is None or (
            len(projected) != len(authority)
            or {(e["concept_id"], e["prerequisite_id"]) for e in projected} != authority
        ):
            result["projection_status"] = "unavailable"
    return result


@router.put("/{revision}", dependencies=writes)
def edit_graph(course_id: UUID, revision: int, body: Edit, request: Request, actor: Actor):
    with request.app.state.db.begin() as conn:
        lock_managed_course(conn, actor.id, course_id)
        row = snapshot(conn, course_id, revision, teacher=True)
        require_editable(row, body.edit_version)
        validate_graph(body)
        payload = body.model_dump(exclude={"edit_version"})
        payload["sources"] = resolve_sources(conn, course_id, body.sources, row.graph["sources"])
        updated = (
            conn.execute(
                update(revisions)
                .where(
                    revisions.c.course_id == course_id,
                    revisions.c.graph_revision == revision,
                )
                .values(graph=payload, edit_version=row.edit_version + 1, edited_by=actor.id)
                .returning(revisions)
            )
            .mappings()
            .one()
        )
        return view(updated)


@router.post("/{revision}/approve", dependencies=writes)
def approve_graph(course_id: UUID, revision: int, body: Approve, request: Request, actor: Actor):
    with request.app.state.db.begin() as conn:
        lock_managed_course(conn, actor.id, course_id)
        row = snapshot(conn, course_id, revision, teacher=True)
        require_editable(row, body.edit_version)
        if not row.graph["concepts"]:
            raise HTTPException(422, "Add at least one concept before approval")
        approved = (
            conn.execute(
                update(revisions)
                .where(
                    revisions.c.course_id == course_id,
                    revisions.c.graph_revision == revision,
                )
                .values(
                    status="approved",
                    approved_by=actor.id,
                    approved_at=func.now(),
                    projection_status="pending",
                    projection_due=func.now(),
                )
                .returning(revisions)
            )
            .mappings()
            .one()
        )
        return view(approved)


@router.post("/{revision}/rebuild", dependencies=writes)
def rebuild_graph(course_id: UUID, revision: int, request: Request, actor: Actor):
    engine = request.app.state.db
    with engine.connect() as conn:
        require_course_access(conn, actor.id, course_id, manage=True)
        row = snapshot(conn, course_id, revision, teacher=False)
    state = graph.rebuild(engine, row.course_id, row.graph_revision)
    if state == "failed":
        raise HTTPException(503, "Graph projection unavailable. Approved snapshot is available.")
    return {"projection_status": state}


@router.get("/{revision}/source")
def preview_source(
    course_id: UUID, revision: int, concept_id: Key, chunk_id: str, request: Request, actor: Actor
):
    with request.app.state.db.connect() as conn:
        course = require_course_access(conn, actor.id, course_id)
        row = snapshot(conn, course_id, revision, teacher=course.membership_role == "teacher")
        source = next(
            (
                s
                for s in row.graph["sources"]
                if s["concept_id"] == concept_id and s["chunk_id"] == chunk_id
            ),
            None,
        )
        if source is None:
            raise CourseNotFound
        version = (
            conn.execute(
                select(material_versions, materials.c.filename)
                .join(materials)
                .where(
                    material_versions.c.id == UUID(source["version_id"]),
                    materials.c.course_id == course_id,
                    material_versions.c.status == "ready",
                )
            )
            .mappings()
            .one_or_none()
        )
        if version is None:
            raise CourseNotFound
    return stream_pdf(request, version)
