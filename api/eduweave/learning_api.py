from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import Field
from sqlalchemy import insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from eduweave import graph
from eduweave import learning_service as service
from eduweave import practice_service as practice
from eduweave.agent_contracts import Contract, TutorQuestion
from eduweave.agent_tools import publication_context
from eduweave.auth import same_origin_write
from eduweave.authoring_api import load_version, visible_version
from eduweave.course_api import Actor
from eduweave.learning_models import conversations, records
from eduweave.practice_api import student_write
from eduweave.practice_models import learning_events, submissions, tasks

router = APIRouter(prefix="/api/v1/courses/{course_id}/learning", tags=["learning"])
writes = [Depends(same_origin_write)]


class Question(Contract):
    question: TutorQuestion
    after_turn: int = Field(ge=0, strict=True)


def owner(course_id, actor_id):
    return {"course_id": course_id, "student_id": actor_id}


def conversation(conn, scope, conversation_id, *, lock=False):
    query = select(conversations).filter_by(**scope, id=conversation_id)
    if lock:
        query = query.with_for_update()
    row = conn.execute(query).mappings().one_or_none()
    if row is None:
        raise HTTPException(404, "Conversation not found")
    return row


def result_rows(conn, scope, chat, limit):
    rows = conn.execute(
        select(records.c.turn_number, records.c.result)
        .filter_by(**scope, conversation_id=chat.id)
        .where(records.c.turn_number <= chat.turn_count)
        .order_by(records.c.turn_number.desc())
        .limit(limit)
    ).all()
    return [dict(row.result, turn_number=row.turn_number) for row in reversed(rows)]


def inputs(conn, course_id, actor_id, number):
    publication = load_version(conn, course_id, number)
    context = service.management_context(conn, publication, actor_id)
    binding = publication_context(conn, publication, actor_id)
    approved = {}
    if binding.graph_revision is not None:
        approved = graph.snapshot(conn, course_id, binding.graph_revision, teacher=False).graph
    return binding, context, visible_version(publication, teacher=True), approved


def require_current_turn(row, expected):
    if row.turn_count != expected:
        raise HTTPException(409, "Conversation changed. Reload turns and try again.")


@router.get("")
def workspace(course_id: UUID, request: Request, actor: Actor):
    scope = owner(course_id, actor.id)
    with request.app.state.db.connect() as conn:
        practice.require_student(conn, actor.id, course_id)
        version = load_version(conn, course_id)
        chats = (
            conn.execute(
                select(
                    conversations.c.id, conversations.c.version_number, conversations.c.turn_count
                )
                .filter_by(**scope)
                .order_by(conversations.c.created_at.desc(), conversations.c.id)
                .limit(100)
            )
            .mappings()
            .all()
        )
        latest = conn.scalar(
            select(records.c.result["path"])
            .filter_by(**scope, version_number=version.number)
            .order_by(records.c.created_at.desc(), records.c.id.desc())
            .limit(1)
        )
        return {"version_number": version.number, "conversations": chats, "path": latest}


@router.post("/conversations", status_code=201, dependencies=writes)
def start(course_id: UUID, request: Request, actor: Actor):
    with request.app.state.db.begin() as conn:
        student_write(conn, course_id, actor.id)
        publication = load_version(conn, course_id)
        return (
            conn.execute(
                insert(conversations)
                .values(**owner(course_id, actor.id), version_number=publication.number)
                .returning(
                    conversations.c.id, conversations.c.version_number, conversations.c.turn_count
                )
            )
            .mappings()
            .one()
        )


@router.get("/conversations/{conversation_id}")
def read(course_id: UUID, conversation_id: UUID, request: Request, actor: Actor):
    scope = owner(course_id, actor.id)
    with request.app.state.db.connect() as conn:
        practice.require_student(conn, actor.id, course_id)
        row = conversation(conn, scope, conversation_id)
        return {
            "id": row.id,
            "version_number": row.version_number,
            "turn_count": row.turn_count,
            "turns": result_rows(conn, scope, row, 50),
        }


@router.post("/conversations/{conversation_id}/turns", status_code=201, dependencies=writes)
def ask(course_id: UUID, conversation_id: UUID, body: Question, request: Request, actor: Actor):
    engine = request.app.state.db
    scope = owner(course_id, actor.id)
    with engine.connect() as conn:
        practice.require_student(conn, actor.id, course_id)
        row = conversation(conn, scope, conversation_id)
        require_current_turn(row, body.after_turn)
        history = [
            {"question": item["question"], "answer": item["answer"]["answer"][:1200]}
            for item in result_rows(conn, scope, row, 4)
        ]
        binding = inputs(conn, course_id, actor.id, row.version_number)

    result = service.build_turn(engine, *binding, body.question, history)
    # Concurrent callers may generate independently, but only a turn based on the current head wins.
    with engine.begin() as conn:
        student_write(conn, course_id, actor.id)
        row = conversation(conn, scope, conversation_id, lock=True)
        require_current_turn(row, body.after_turn)
        number = row.turn_count + 1
        conn.execute(
            insert(records).values(
                **scope,
                version_number=row.version_number,
                conversation_id=row.id,
                turn_number=number,
                result=result,
            )
        )
        conn.execute(
            update(conversations).where(conversations.c.id == row.id).values(turn_count=number)
        )
        return dict(result, turn_number=number)


def own_submission(conn, scope, submission_id):
    practice.require_student(conn, scope["student_id"], scope["course_id"])
    row = (
        conn.execute(
            select(
                submissions.c.id,
                submissions.c.selected_index,
                submissions.c.correct,
                tasks.c.section_id,
                tasks.c.question_index,
                tasks.c.version_number,
                learning_events.c.id.label("event_id"),
            )
            .join(tasks, tasks.c.id == submissions.c.task_id)
            .join(learning_events, learning_events.c.submission_id == submissions.c.id)
            .where(
                submissions.c.id == submission_id,
                submissions.c.student_id == scope["student_id"],
                tasks.c.course_id == scope["course_id"],
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise HTTPException(404, "Submission not found")
    return row


def saved_feedback(conn, scope, submission_id):
    return conn.scalar(select(records.c.result).filter_by(**scope, submission_id=submission_id))


@router.get("/practice/{submission_id}")
def read_feedback(course_id: UUID, submission_id: UUID, request: Request, actor: Actor):
    scope = owner(course_id, actor.id)
    with request.app.state.db.connect() as conn:
        own_submission(conn, scope, submission_id)
        result = saved_feedback(conn, scope, submission_id)
        if result is None:
            raise HTTPException(404, "Practice feedback not generated")
        return result


@router.post("/practice/{submission_id}", dependencies=writes)
def practice_feedback(course_id: UUID, submission_id: UUID, request: Request, actor: Actor):
    engine = request.app.state.db
    scope = owner(course_id, actor.id)
    with engine.connect() as conn:
        attempt = own_submission(conn, scope, submission_id)
        cached = saved_feedback(conn, scope, submission_id)
        if cached is not None:
            return cached
        binding = inputs(conn, course_id, actor.id, attempt.version_number)
        snapshot = binding[2]
        section = practice.section_in(snapshot, attempt.section_id)
        question = section["practices"][attempt.question_index]

    result = service.build_feedback(engine, *binding, attempt, section, question)
    # Grading, the submitted answer and its event were committed by the submission endpoint.
    with engine.begin() as conn:
        student_write(conn, course_id, actor.id)
        own_submission(conn, scope, submission_id)
        conn.execute(
            pg_insert(records)
            .values(
                **scope,
                version_number=attempt.version_number,
                submission_id=submission_id,
                result=result,
            )
            .on_conflict_do_nothing(constraint="uq_learning_submission")
        )
        return saved_feedback(conn, scope, submission_id)
