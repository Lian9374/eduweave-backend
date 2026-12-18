from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from sqlalchemy import select

from eduweave import workflow_store
from eduweave.course_api import Actor
from eduweave.learning_models import records
from eduweave.practice_service import require_student
from eduweave.workflow_models import events, runs

router = APIRouter(prefix="/api/v1", tags=["observatory"])

EVENT_FIELDS = {
    "status",
    "node_key",
    "attempt_no",
    "resume_count",
    "action",
    "version_number",
    "draft_revision",
}


def require_admin(actor):
    if actor.role != "admin":
        raise HTTPException(403, "Administrator required")


def run_summary(row):
    return {
        "run_id": row.id,
        "definition": row.definition,
        "trace_mode": row.input.get("trace_mode", "fixture"),
        "status": row.status,
        "event_seq": row.event_seq,
        "error_code": row.error_code,
        "created_at": row.created_at,
        "finished_at": row.finished_at,
    }


@router.get("/observatory/runs")
def list_runs(request: Request, actor: Actor):
    require_admin(actor)
    with request.app.state.db.connect() as conn:
        query = select(runs).order_by(runs.c.created_at.desc(), runs.c.id).limit(50)
        return [run_summary(row) for row in conn.execute(query).mappings()]


@router.get("/observatory/runs/{run_id}/history")
def replay(
    run_id: UUID,
    request: Request,
    actor: Actor,
    after: int = Query(default=0, ge=0, le=2**63 - 1),
    until: int | None = Query(default=None, ge=0, le=2**63 - 1),
):
    require_admin(actor)
    with request.app.state.db.connect() as conn:
        try:
            run = workflow_store.load(conn, run_id)
        except workflow_store.RunNotFound as error:
            raise HTTPException(404, "Run not found") from error
        boundary = min(run.event_seq, until) if until is not None else run.event_seq
        rows = conn.execute(
            select(events)
            .where(events.c.run_id == run_id, events.c.seq > after, events.c.seq <= boundary)
            .order_by(events.c.seq)
            .limit(100)
        ).mappings()
        return {
            "until": boundary,
            "events": [
                dict(
                    {key: row.data[key] for key in EVENT_FIELDS.intersection(row.data)},
                    id=row.seq,
                    kind=row.kind,
                    at=row.created_at,
                )
                for row in rows
            ],
        }


@router.get("/courses/{course_id}/learning/observatory")
def own_activity(course_id: UUID, request: Request, actor: Actor):
    with request.app.state.db.connect() as conn:
        require_student(conn, actor.id, course_id)
        rows = conn.execute(
            select(
                records.c.id,
                records.c.created_at,
                records.c.version_number,
                records.c.conversation_id,
                records.c.result["trace"].label("trace"),
            )
            .filter_by(course_id=course_id, student_id=actor.id)
            .order_by(records.c.created_at.desc(), records.c.id)
            .limit(50)
        ).mappings()
        return [
            {
                "id": row.id,
                "created_at": row.created_at,
                "version_number": row.version_number,
                "kind": "conversation" if row.conversation_id is not None else "practice",
                "steps": [
                    {key: step[key] for key in ("role", "task", "mode", "status") if key in step}
                    for step in row.trace
                ],
            }
            for row in rows
        ]
