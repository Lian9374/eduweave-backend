from copy import deepcopy
from os import environ
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field, StringConstraints
from sqlalchemy import select

from eduweave import authoring
from eduweave import workflow_store as store
from eduweave.agent_contracts import CourseDraft
from eduweave.agent_models import ModelUnavailable, configured_model
from eduweave.auth import same_origin_write
from eduweave.course_api import Actor
from eduweave.course_permissions import lock_managed_course, require_course_access
from eduweave.material_api import stream_pdf
from eduweave.material_models import material_versions, materials
from eduweave.publication_models import published, versions
from eduweave.workflow_api import StateGuard, StrictBody, public, scoped_run

router = APIRouter(prefix="/api/v1/courses/{course_id}", tags=["course authoring"])
writes = [Depends(same_origin_write)]


class Start(StrictBody):
    objective: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)
    ]
    material_version_ids: list[UUID] = Field(min_length=1, max_length=30)
    graph_revision: int | None = Field(default=None, ge=1)
    fixture: bool = Field(default=False, strict=True)
    demo_curriculum: bool = Field(default=False, strict=True)


class EditDraft(StateGuard):
    draft_revision: int = Field(ge=1, strict=True)
    draft: CourseDraft


@router.get("/authoring-options")
def options(course_id: UUID, request: Request, actor: Actor):
    with request.app.state.db.connect() as conn:
        require_course_access(conn, actor.id, course_id, manage=True)
    return {"fixture_enabled": environ.get("WORKFLOW_DEMO_ENABLED", "").lower() == "true"}


@router.post("/authoring-runs", status_code=201, dependencies=writes)
def start(course_id: UUID, payload: Start, request: Request, actor: Actor):
    if len(set(payload.material_version_ids)) != len(payload.material_version_ids):
        raise HTTPException(422, "Duplicate material bindings")
    with request.app.state.db.begin() as conn:
        lock_managed_course(conn, actor.id, course_id)
        data = payload.model_dump(mode="json", exclude={"fixture"}, exclude_defaults=True)
        data.setdefault("graph_revision", None)
        try:
            data["index_ids"] = authoring.validate_bindings(conn, course_id, data)
            if payload.fixture or payload.demo_curriculum:
                if environ.get("WORKFLOW_DEMO_ENABLED", "").lower() != "true":
                    raise HTTPException(404, "Authoring fixture is disabled")
                data.update(trace_mode="fixture", model=None)
            else:
                adapter = configured_model()
                data.update(trace_mode=adapter.mode, model=getattr(adapter, "model", None))
            data["base_version"] = authoring.active_version(conn, course_id)
            run_id = store.create(conn, course_id, actor.id, data, definition=store.AUTHORING)
        except authoring.AuthoringConflict as error:
            raise HTTPException(409, error.code) from error
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        except ModelUnavailable as error:
            raise HTTPException(503, "Agent model configuration is unavailable") from error
        return public(store.load(conn, run_id))


@router.patch("/authoring-runs/{run_id}/draft", dependencies=writes)
def edit(course_id: UUID, run_id: UUID, body: EditDraft, request: Request, actor: Actor):
    with request.app.state.db.begin() as conn:
        row = scoped_run(conn, course_id, run_id, actor.id, writable=True)
        if row.definition != store.AUTHORING:
            raise HTTPException(404, "Authoring run not found")
        try:
            authoring.edit(conn, row, actor.id, body.state_version, body.draft_revision, body.draft)
        except store.RunConflict as error:
            raise HTTPException(409, public(row)["draft_revision"]) from error
        except authoring.AuthoringConflict as error:
            raise HTTPException(422, error.code) from error
        return public(store.load(conn, run_id))


def load_version(conn, course_id, number=None):
    query = select(versions).where(versions.c.course_id == course_id)
    if number is None:
        query = query.join(
            published,
            (published.c.course_id == versions.c.course_id)
            & (published.c.version_number == versions.c.number),
        )
    else:
        query = query.where(versions.c.number == number)
    row = conn.execute(query).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "Published course version not found")
    return row


def visible_version(row, *, teacher):
    data = deepcopy(row.snapshot)
    if not teacher:
        data.pop("improvement", None)
        for section in data["draft"]["sections"]:
            for practice in section["practices"]:
                del practice["correct_index"], practice["explanation"]
    for evidence in data["evidence"]:
        evidence["url"] = (
            f"/api/v1/courses/{row.course_id}/versions/{row.number}/materials/"
            f"{evidence['version_id']}/preview#page={evidence['page']}"
        )
    return dict(
        data,
        version=row.number,
        draft_revision=row.draft_revision,
        course_id=row.course_id,
        published_at=row.published_at,
    )


@router.get("/published")
def current(course_id: UUID, request: Request, actor: Actor):
    with request.app.state.db.connect() as conn:
        member = require_course_access(conn, actor.id, course_id)
        return visible_version(
            load_version(conn, course_id), teacher=member.membership_role == "teacher"
        )


@router.get("/versions/{number}")
def read(course_id: UUID, number: int, request: Request, actor: Actor):
    with request.app.state.db.connect() as conn:
        member = require_course_access(conn, actor.id, course_id)
        return visible_version(
            load_version(conn, course_id, number), teacher=member.membership_role == "teacher"
        )


@router.get("/versions")
def list_versions(course_id: UUID, request: Request, actor: Actor):
    with request.app.state.db.connect() as conn:
        require_course_access(conn, actor.id, course_id)
        rows = conn.execute(
            select(versions.c.number, versions.c.draft_revision, versions.c.published_at)
            .where(versions.c.course_id == course_id)
            .order_by(versions.c.number.desc())
        ).mappings()
        return [dict(row) for row in rows]


@router.get("/versions/{number}/materials/{version_id}/preview")
def material(course_id: UUID, number: int, version_id: UUID, request: Request, actor: Actor):
    with request.app.state.db.connect() as conn:
        require_course_access(conn, actor.id, course_id)
        publication = load_version(conn, course_id, number)
        if str(version_id) not in publication.snapshot["material_version_ids"]:
            raise HTTPException(404, "Material version is outside this publication")
        version = (
            conn.execute(
                select(material_versions, materials.c.filename)
                .join(materials)
                .where(
                    material_versions.c.id == version_id,
                    materials.c.course_id == course_id,
                    material_versions.c.status == "ready",
                )
            )
            .mappings()
            .one_or_none()
        )
        if version is None:
            raise HTTPException(404, "Material version not found")
    return stream_pdf(request, version)
