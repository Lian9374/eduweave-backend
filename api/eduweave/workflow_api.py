import asyncio
import json
from os import environ
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select

from eduweave import authoring
from eduweave import workflow_store as store
from eduweave.auth import get_current_user, same_origin_write
from eduweave.course_api import Actor
from eduweave.course_permissions import (
    CourseManagementDenied,
    CourseNotFound,
    lock_managed_course,
    require_course_access,
)
from eduweave.workflow_models import artifacts, attempts, events, runs

router = APIRouter(prefix="/api/v1/courses/{course_id}/runs", tags=["workflows"])
write = [Depends(same_origin_write)]
PUBLIC_FIELDS = (
    "id",
    "course_id",
    "definition",
    "status",
    "state_version",
    "event_seq",
    "resume_count",
    "checkpoint_id",
    "current_node",
    "error_code",
    "recoverable",
    "created_at",
    "deadline_at",
    "finished_at",
)


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DemoInput(StrictBody):
    label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    mode: Literal["success", "retry_once", "recover", "slow_finish"] = "success"
    material_version_ids: list[UUID] = Field(default_factory=list, max_length=30)
    graph_revision: int | None = Field(default=None, ge=1)


class StateGuard(StrictBody):
    state_version: int = Field(ge=1, strict=True)


class Approval(StateGuard):
    action: Literal["approve", "reject"]
    draft_revision: int | None = Field(default=None, ge=1, strict=True)


def public(row):
    result = {key: row[key] for key in PUBLIC_FIELDS if key != "id"}
    if row.definition == store.AUTHORING:
        node = row.current_node or ""
        result["draft_revision"] = (
            authoring.gate_revision(node) if node.startswith("author-approval:") else None
        )
        result["trace_mode"] = row.input["trace_mode"]
        if link := row.input.get("improvement"):
            result["improvement"] = {
                "report_id": link["report_id"],
                "item_number": link["item_number"],
            }
    return dict(result, run_id=row.id)


def scoped_run(conn, course_id, run_id, actor_id, *, writable=False):
    if writable:
        lock_managed_course(conn, actor_id, course_id)
    else:
        require_course_access(conn, actor_id, course_id, manage=True)
    try:
        return store.load(conn, run_id, course_id=course_id, lock=writable)
    except store.RunNotFound as error:
        raise HTTPException(404, "Run not found") from error


@router.get("")
def list_runs(course_id: UUID, request: Request, actor: Actor):
    with request.app.state.db.connect() as conn:
        require_course_access(conn, actor.id, course_id, manage=True)
        rows = conn.execute(
            select(runs)
            .where(runs.c.course_id == course_id)
            .order_by(runs.c.created_at.desc(), runs.c.id)
            .limit(50)
        ).mappings()
        return [
            dict(public(row), label=row.input.get("objective", row.input.get("label")))
            for row in rows
        ]


@router.post("", status_code=201, dependencies=write)
def create_run(course_id: UUID, payload: DemoInput, request: Request, actor: Actor):
    if environ.get("WORKFLOW_DEMO_ENABLED", "").lower() != "true":
        raise HTTPException(404, "Demo workflow is disabled")
    if len(set(payload.material_version_ids)) != len(payload.material_version_ids):
        raise HTTPException(422, "Duplicate material bindings")
    with request.app.state.db.begin() as conn:
        lock_managed_course(conn, actor.id, course_id)
        try:
            run_id = store.create(conn, course_id, actor.id, payload.model_dump(mode="json"))
        except ValueError as error:
            raise HTTPException(422, str(error)) from error
        return public(store.load(conn, run_id))


@router.get("/{run_id}")
def read_run(course_id: UUID, run_id: UUID, request: Request, actor: Actor):
    with request.app.state.db.connect() as conn:
        row = scoped_run(conn, course_id, run_id, actor.id)
        history = conn.execute(
            select(attempts)
            .where(attempts.c.run_id == run_id)
            .order_by(attempts.c.started_at, attempts.c.attempt_no)
        ).mappings()
        attempt_rows = [dict(item) for item in history]
        outputs = conn.execute(
            select(artifacts).where(artifacts.c.run_id == run_id).order_by(artifacts.c.created_at)
        ).mappings()
        return dict(public(row), attempts=attempt_rows, artifacts=[dict(item) for item in outputs])


def act(request, course_id, run_id, actor_id, command, version, draft_revision=None):
    with request.app.state.db.begin() as conn:
        row = scoped_run(conn, course_id, run_id, actor_id, writable=True)
        try:
            gate = store.GATE_KEY
            if row.definition == store.AUTHORING and command in {"approve", "reject"}:
                if draft_revision is None:
                    raise HTTPException(422, "Draft revision is required")
                gate = authoring.gate_key(draft_revision)
                if command == "approve":
                    authoring.approve_guard(conn, row, draft_revision)
            store.act(conn, row, actor_id, command, version, gate_key=gate)
        except authoring.AuthoringConflict as error:
            raise HTTPException(409, error.code) from error
        except store.RunConflict as error:
            raise HTTPException(
                409,
                {
                    "status": row.status,
                    "state_version": row.state_version,
                    "draft_revision": public(row).get("draft_revision"),
                },
            ) from error
        return public(store.load(conn, run_id))


@router.post("/{run_id}/approval", dependencies=write)
def approve(course_id: UUID, run_id: UUID, payload: Approval, request: Request, actor: Actor):
    return act(
        request,
        course_id,
        run_id,
        actor.id,
        payload.action,
        payload.state_version,
        payload.draft_revision,
    )


@router.post("/{run_id}/resume", dependencies=write)
def resume(course_id: UUID, run_id: UUID, payload: StateGuard, request: Request, actor: Actor):
    return act(request, course_id, run_id, actor.id, "resume", payload.state_version)


@router.post("/{run_id}/cancel", dependencies=write)
def cancel(course_id: UUID, run_id: UUID, payload: StateGuard, request: Request, actor: Actor):
    return act(request, course_id, run_id, actor.id, "cancel", payload.state_version)


def get_events(request, course_id, run_id, after):
    actor = get_current_user(request)
    with request.app.state.db.connect() as conn:
        row = scoped_run(conn, course_id, run_id, actor.id)
        items = (
            conn.execute(
                select(events)
                .where(events.c.run_id == run_id, events.c.seq > after)
                .order_by(events.c.seq)
                .limit(100)
            )
            .mappings()
            .all()
        )
        terminal = row.status in {"COMPLETED", "CANCELLED"} or (
            row.status == "FAILED" and not row.recoverable
        )
        return items, terminal


@router.get("/{run_id}/history")
def replay_events(
    course_id: UUID,
    run_id: UUID,
    request: Request,
    actor: Actor,
    after: int = Query(default=0, ge=0, le=2**63 - 1),
    until: int | None = Query(default=None, ge=0, le=2**63 - 1),
):
    with request.app.state.db.connect() as conn:
        row = scoped_run(conn, course_id, run_id, actor.id)
        boundary = min(row.event_seq, until) if until is not None else row.event_seq
        items = conn.execute(
            select(events)
            .where(events.c.run_id == run_id, events.c.seq > after, events.c.seq <= boundary)
            .order_by(events.c.seq)
            .limit(100)
        ).mappings()
        return {
            "until": boundary,
            "events": [
                dict(item.data, id=item.seq, kind=item.kind, at=item.created_at.isoformat())
                for item in items
            ],
        }


@router.get("/{run_id}/events")
async def stream_events(
    course_id: UUID,
    run_id: UUID,
    request: Request,
    actor: Actor,
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID")] = None,
):
    cursor = 0
    if last_event_id:
        if not last_event_id.isascii() or not last_event_id.isdecimal() or len(last_event_id) > 19:
            raise HTTPException(400, "Invalid Last-Event-ID")
        cursor = int(last_event_id)

    def check_scope():
        with request.app.state.db.connect() as conn:
            return scoped_run(conn, course_id, run_id, actor.id).event_seq

    if cursor > await run_in_threadpool(check_scope):
        raise HTTPException(409, "Last-Event-ID exceeds the current event sequence")

    async def stream():
        position = cursor
        heartbeat = monotonic()
        while not await request.is_disconnected():
            try:
                batch, terminal = await run_in_threadpool(
                    get_events, request, course_id, run_id, position
                )
            except (HTTPException, CourseNotFound, CourseManagementDenied):
                return
            for row in batch:
                data = json.dumps({"kind": row.kind, "at": row.created_at.isoformat(), **row.data})
                position = row.seq
                yield f"id: {position}\nevent: workflow\ndata: {data}\n\n"
            if batch:
                heartbeat = monotonic()
                continue
            if terminal:
                return
            if monotonic() - heartbeat >= 5:
                yield ": heartbeat\n\n"
                heartbeat = monotonic()
            await asyncio.sleep(0.4)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )
