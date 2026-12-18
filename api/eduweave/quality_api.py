from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import Field
from sqlalchemy import insert, select

from eduweave import authoring, quality
from eduweave import workflow_store as store
from eduweave.agent_contracts import Contract, CourseQualityReport, ProgressTask
from eduweave.agent_models import ModelUnavailable, configured_model
from eduweave.auth import same_origin_write
from eduweave.authoring_api import load_version, visible_version
from eduweave.course_api import Actor
from eduweave.course_permissions import lock_managed_course, require_course_access
from eduweave.practice_service import progress_snapshot
from eduweave.quality_models import reports
from eduweave.workflow_api import public
from eduweave.workflow_models import runs

router = APIRouter(prefix="/api/v1/courses/{course_id}/quality", tags=["course quality"])
writes = [Depends(same_origin_write)]


class ReportRequest(ProgressTask):
    course_version_number: int = Field(ge=1, strict=True)


class RevisionRequest(Contract):
    request_key: UUID


def report_in(conn, course_id, report_id):
    row = (
        conn.execute(select(reports).filter_by(course_id=course_id, id=report_id))
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise HTTPException(404, "Quality report not found")
    return row


def view(row):
    return dict(id=row.id, created_at=row.created_at, **row.payload)


@router.get("/reports")
def list_reports(course_id: UUID, request: Request, actor: Actor):
    with request.app.state.db.connect() as conn:
        require_course_access(conn, actor.id, course_id, manage=True)
        return (
            conn.execute(
                select(reports.c.id, reports.c.version_number, reports.c.created_at)
                .where(reports.c.course_id == course_id)
                .order_by(reports.c.created_at.desc(), reports.c.id)
                .limit(100)
            )
            .mappings()
            .all()
        )


@router.post("/reports", dependencies=writes, status_code=201)
def create_report(course_id: UUID, body: ReportRequest, request: Request, actor: Actor):
    with request.app.state.db.begin() as conn:
        lock_managed_course(conn, actor.id, course_id)
        publication = load_version(conn, course_id, body.course_version_number)
        facts = progress_snapshot(conn, course_id, actor.id, body)
        report = quality.evaluate(conn, visible_version(publication, teacher=True), facts)
        row = (
            conn.execute(
                insert(reports)
                .values(
                    course_id=course_id,
                    version_number=publication.number,
                    created_by=actor.id,
                    payload=report.model_dump(mode="json"),
                )
                .returning(reports)
            )
            .mappings()
            .one()
        )
        return view(row)


@router.get("/reports/{report_id}")
def read_report(course_id: UUID, report_id: UUID, request: Request, actor: Actor):
    with request.app.state.db.connect() as conn:
        require_course_access(conn, actor.id, course_id, manage=True)
        return view(report_in(conn, course_id, report_id))


def item_runs(course_id, report_id, item_number):
    link = runs.c.input["improvement"]
    return select(runs).where(
        runs.c.course_id == course_id,
        runs.c.definition == store.AUTHORING,
        link["report_id"].astext == str(report_id),
        link["item_number"].astext == str(item_number),
    )


@router.get("/reports/{report_id}/items/{item_number}/runs")
def revision_history(
    course_id: UUID, report_id: UUID, item_number: int, request: Request, actor: Actor
):
    with request.app.state.db.connect() as conn:
        require_course_access(conn, actor.id, course_id, manage=True)
        report_in(conn, course_id, report_id)
        query = item_runs(course_id, report_id, item_number).order_by(runs.c.created_at.desc())
        return [public(row) for row in conn.execute(query.limit(20)).mappings()]


@router.post("/reports/{report_id}/items/{item_number}/runs", dependencies=writes, status_code=201)
def start_revision(
    course_id: UUID,
    report_id: UUID,
    item_number: int,
    body: RevisionRequest,
    request: Request,
    response: Response,
    actor: Actor,
):
    with request.app.state.db.begin() as conn:
        lock_managed_course(conn, actor.id, course_id)
        row = report_in(conn, course_id, report_id)
        report = CourseQualityReport.model_validate(row.payload)
        item = next((item for item in report.items if item.number == item_number), None)
        if item is None:
            raise HTTPException(404, "Quality report item not found")
        query = item_runs(course_id, report_id, item_number)
        replay = (
            conn.execute(
                query.where(
                    runs.c.input["improvement"]["request_key"].astext == str(body.request_key)
                )
            )
            .mappings()
            .one_or_none()
        )
        if replay is not None:
            response.status_code = 200
            return public(replay)
        if authoring.active_version(conn, course_id) != row.version_number:
            raise HTTPException(409, "publication_state_changed")
        if conn.scalar(
            query.with_only_columns(runs.c.id)
            .where(runs.c.status.in_(("PENDING", "RUNNING", "WAITING_FOR_APPROVAL")))
            .limit(1)
        ):
            raise HTTPException(409, "quality_revision_already_active")
        publication = load_version(conn, course_id, row.version_number)
        data = {
            "objective": publication.snapshot["objective"],
            "material_version_ids": publication.snapshot["material_version_ids"],
            "graph_revision": publication.snapshot["graph_revision"],
            "base_version": publication.number,
            "index_ids": conn.scalar(
                select(runs.c.input["index_ids"]).where(runs.c.id == publication.run_id)
            ),
            "improvement": {
                "report_id": str(report_id),
                "item_number": item_number,
                "request_key": str(body.request_key),
                "item": item.model_dump(mode="json", exclude={"samples"}),
            },
        }
        try:
            authoring.validate_bindings(conn, course_id, data)
            adapter = configured_model()
            data.update(trace_mode=adapter.mode, model=getattr(adapter, "model", None))
            run_id = store.create(conn, course_id, actor.id, data, definition=store.AUTHORING)
        except authoring.AuthoringConflict as error:
            raise HTTPException(409, error.code) from error
        except ModelUnavailable as error:
            raise HTTPException(503, "Agent model configuration is unavailable") from error
        return public(store.load(conn, run_id))


@router.get("/versions/{number}/difference")
def version_diff(course_id: UUID, number: int, request: Request, actor: Actor):
    with request.app.state.db.connect() as conn:
        require_course_access(conn, actor.id, course_id, manage=True)
        if number < 2:
            raise HTTPException(404, "Earlier version not found")
        before = load_version(conn, course_id, number - 1)
        after = load_version(conn, course_id, number)
        return {
            "base_version": before.number,
            "version": after.number,
            "diff": authoring.difference(before.snapshot["draft"], after.snapshot["draft"]),
            "patch": after.snapshot.get("improvement"),
        }
