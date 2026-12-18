from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import Field, StringConstraints
from sqlalchemy import and_, func, insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from eduweave import practice_service as service
from eduweave.agent_contracts import Contract, Key, LearningContext, ProgressSnapshot, ProgressTask
from eduweave.auth import same_origin_write
from eduweave.authoring_api import load_version
from eduweave.course_api import Actor
from eduweave.course_models import course_members, courses
from eduweave.course_permissions import lock_managed_course, require_course_access
from eduweave.identity import users
from eduweave.practice_models import assignments, feedback, learning_events, submissions, tasks
from eduweave.publication_models import versions

router = APIRouter(prefix="/api/v1/courses/{course_id}", tags=["practice"])
writes = [Depends(same_origin_write)]


class QuestionRef(Contract):
    course_version_number: int = Field(ge=1, strict=True)
    section_id: Key
    question_index: int = Field(ge=0, strict=True)


class Assign(QuestionRef):
    student_ids: list[UUID] = Field(min_length=1, max_length=500)


class Answer(Contract):
    idempotency_key: UUID
    selected_index: int = Field(ge=0, strict=True)


class FeedbackInput(Contract):
    course_version_number: int = Field(ge=1, strict=True)
    section_id: Key
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


def student_write(conn, course_id, actor_id):
    # Membership writes use an exclusive course lock.
    service.require_student(conn, actor_id, course_id)
    conn.execute(select(courses.c.id).where(courses.c.id == course_id).with_for_update(read=True))
    service.require_student(conn, actor_id, course_id)


@router.post("/practice-tasks", dependencies=writes, status_code=201)
def assign(course_id: UUID, body: Assign, request: Request, actor: Actor):
    with request.app.state.db.begin() as conn:
        lock_managed_course(conn, actor.id, course_id)
        version = load_version(conn, course_id, body.course_version_number)
        service.question_in(version.snapshot, body.section_id, body.question_index)
        students = set(body.student_ids)
        allowed = set(
            conn.scalars(
                select(course_members.c.user_id)
                .join(users)
                .where(
                    course_members.c.course_id == course_id,
                    course_members.c.user_id.in_(students),
                    course_members.c.role == "student",
                    course_members.c.removed_at.is_(None),
                    users.c.role == "student",
                )
            )
        )
        if allowed != students or len(students) != len(body.student_ids):
            raise HTTPException(422, "Choose distinct current students of this course")
        task_id = conn.scalar(
            insert(tasks)
            .values(
                course_id=course_id,
                version_number=version.number,
                created_by=actor.id,
                section_id=body.section_id,
                question_index=body.question_index,
            )
            .returning(tasks.c.id)
        )
        conn.execute(
            insert(assignments),
            [{"task_id": task_id, "student_id": student} for student in body.student_ids],
        )
        return {"id": task_id, "assigned": len(students)}


def task_query(course_id):
    return (
        select(tasks, versions.c.snapshot)
        .join(
            versions,
            and_(
                tasks.c.course_id == versions.c.course_id,
                tasks.c.version_number == versions.c.number,
            ),
        )
        .where(tasks.c.course_id == course_id)
    )


def task_views(conn, course_id, actor_id, task_id=None):
    member = require_course_access(conn, actor_id, course_id)
    query = task_query(course_id)
    if task_id is not None:
        query = query.where(tasks.c.id == task_id)
    teacher = member.membership_role == "teacher"
    if teacher:
        count = (
            select(func.count())
            .select_from(assignments)
            .where(assignments.c.task_id == tasks.c.id)
            .scalar_subquery()
        )
        query = query.add_columns(count.label("assigned"))
    else:
        latest = service.latest_attempts(course_id, student_id=actor_id)
        query = (
            query.join(assignments, tasks.c.id == assignments.c.task_id)
            .outerjoin(latest, latest.c.task_id == tasks.c.id)
            .where(assignments.c.student_id == actor_id)
            .add_columns(
                latest.c.id.label("last_submission_id"),
                latest.c.selected_index,
                latest.c.correct,
                latest.c.submitted_at,
            )
        )
    rows = conn.execute(query.order_by(tasks.c.created_at.desc(), tasks.c.id)).mappings()
    result = []
    for row in rows:
        question = service.question_in(row.snapshot, row.section_id, row.question_index)
        view = {
            key: row[key]
            for key in (
                "id",
                "version_number",
                "section_id",
                "question_index",
                "created_at",
            )
        }
        view.update(question=question["question"], options=question["options"])
        if teacher:
            view["assigned"] = row.assigned
        elif row.last_submission_id is not None:
            view["last_submission"] = {
                "id": row.last_submission_id,
                "selected_index": row.selected_index,
                "correct": row.correct,
                "submitted_at": row.submitted_at,
                "correct_index": question["correct_index"],
                "explanation": question["explanation"],
            }
        result.append(view)
    return result


@router.get("/practice-tasks")
def list_tasks(course_id: UUID, request: Request, actor: Actor):
    with request.app.state.db.connect() as conn:
        return task_views(conn, course_id, actor.id)


@router.get("/practice-tasks/{task_id}")
def read_task(course_id: UUID, task_id: UUID, request: Request, actor: Actor):
    with request.app.state.db.connect() as conn:
        found = task_views(conn, course_id, actor.id, task_id)
        if not found:
            raise HTTPException(404, "Practice task not found")
        return found[0]


@router.post("/practice-tasks/{task_id}/submissions", dependencies=writes, status_code=201)
def submit(
    course_id: UUID, task_id: UUID, body: Answer, request: Request, response: Response, actor: Actor
):
    with request.app.state.db.begin() as conn:
        student_write(conn, course_id, actor.id)
        task = (
            conn.execute(
                task_query(course_id)
                .join(assignments, tasks.c.id == assignments.c.task_id)
                .where(tasks.c.id == task_id, assignments.c.student_id == actor.id)
            )
            .mappings()
            .one_or_none()
        )
        if task is None:
            raise HTTPException(404, "Practice task not found")
        question = service.question_in(task.snapshot, task.section_id, task.question_index)
        if body.selected_index >= len(question["options"]):
            raise HTTPException(422, "Option index is outside the question")
        key = dict(task_id=task_id, student_id=actor.id, idempotency_key=body.idempotency_key)
        row = (
            conn.execute(
                pg_insert(submissions)
                .values(
                    **key,
                    selected_index=body.selected_index,
                    correct=body.selected_index == question["correct_index"],
                )
                .on_conflict_do_nothing(constraint="uq_practice_submission_key")
                .returning(submissions)
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            row = conn.execute(select(submissions).filter_by(**key)).mappings().one()
            if row.selected_index != body.selected_index:
                raise HTTPException(409, "Submission key already used for another answer")
            event_id = conn.scalar(
                select(learning_events.c.id).where(learning_events.c.submission_id == row.id)
            )
            response.status_code = 200
        else:
            event_id = conn.scalar(
                insert(learning_events)
                .values(
                    submission_id=row.id,
                    kind="practice_submitted",
                )
                .returning(learning_events.c.id)
            )
        return {
            "id": row.id,
            "event_id": event_id,
            "task_id": task_id,
            "selected_index": row.selected_index,
            "correct": row.correct,
            "submitted_at": row.submitted_at,
            "correct_index": question["correct_index"],
            "explanation": question["explanation"],
        }


@router.get("/progress", response_model=ProgressSnapshot)
def progress(
    course_id: UUID, window: Annotated[ProgressTask, Query()], request: Request, actor: Actor
):
    with request.app.state.db.connect() as conn:
        return service.progress_snapshot(conn, course_id, actor.id, window)


@router.get("/learning-context", response_model=LearningContext)
def context(
    course_id: UUID, window: Annotated[ProgressTask, Query()], request: Request, actor: Actor
):
    with request.app.state.db.connect() as conn:
        return service.learning_context(conn, course_id, actor.id, window)


@router.post("/feedback", dependencies=writes, status_code=201)
def send_feedback(course_id: UUID, body: FeedbackInput, request: Request, actor: Actor):
    with request.app.state.db.begin() as conn:
        student_write(conn, course_id, actor.id)
        version = load_version(conn, course_id, body.course_version_number)
        section = service.section_in(version.snapshot, body.section_id)
        row = (
            conn.execute(
                insert(feedback)
                .values(
                    course_id=course_id,
                    version_number=version.number,
                    section_id=body.section_id,
                    student_id=actor.id,
                    message=body.message,
                )
                .returning(feedback)
            )
            .mappings()
            .one()
        )
        return dict(row, section_title=section["title"])


@router.get("/feedback")
def own_feedback(course_id: UUID, request: Request, actor: Actor):
    with request.app.state.db.connect() as conn:
        service.require_student(conn, actor.id, course_id)
        rows = conn.execute(
            select(feedback, versions.c.snapshot)
            .join(
                versions,
                and_(
                    versions.c.course_id == feedback.c.course_id,
                    versions.c.number == feedback.c.version_number,
                ),
            )
            .where(
                feedback.c.course_id == course_id,
                feedback.c.student_id == actor.id,
            )
            .order_by(feedback.c.created_at.desc(), feedback.c.id)
        ).mappings()
        result = []
        for row in rows:
            note = dict(row)
            section = service.section_in(note.pop("snapshot"), row.section_id)
            result.append(dict(note, section_title=section["title"]))
        return result
