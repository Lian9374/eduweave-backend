from collections import defaultdict

from fastapi import HTTPException
from sqlalchemy import and_, select

from eduweave.agent_contracts import LearningContext, ProgressSnapshot
from eduweave.authoring_api import load_version
from eduweave.course_permissions import CourseManagementDenied, require_course_access
from eduweave.practice_models import assignments, learning_events, submissions, tasks
from eduweave.publication_models import published


def section_in(snapshot, section_id):
    section = next((s for s in snapshot["draft"]["sections"] if s["id"] == section_id), None)
    if section is None:
        raise HTTPException(404, "Section not found in published version")
    return section


def question_in(snapshot, section_id, index):
    questions = section_in(snapshot, section_id)["practices"]
    if not 0 <= index < len(questions):
        raise HTTPException(404, "Question not found in published version")
    return questions[index]


def require_student(conn, student_id, course_id):
    member = require_course_access(conn, student_id, course_id)
    if member.membership_role != "student":
        raise CourseManagementDenied


def latest_attempts(course_id, *, number=None, student_id=None, window=None):
    query = (
        select(submissions, learning_events.c.id.label("event_id"))
        .join(learning_events)
        .join(tasks, tasks.c.id == submissions.c.task_id)
        .where(tasks.c.course_id == course_id)
        .distinct(submissions.c.task_id, submissions.c.student_id)
        .order_by(
            submissions.c.task_id,
            submissions.c.student_id,
            submissions.c.submitted_at.desc(),
            submissions.c.id.desc(),
        )
    )
    if number is not None:
        query = query.where(tasks.c.version_number == number)
    if student_id is not None:
        query = query.where(submissions.c.student_id == student_id)
    if window is not None:
        query = query.where(
            submissions.c.submitted_at >= window.window_start,
            submissions.c.submitted_at < window.window_end,
        )
    return query.subquery()


def assigned_attempts(conn, course_id, number, window, student_id=None):
    latest = latest_attempts(course_id, number=number, student_id=student_id, window=window)
    query = (
        select(
            tasks.c.id.label("task_id"),
            tasks.c.section_id,
            tasks.c.question_index,
            assignments.c.student_id,
            latest.c.id,
            latest.c.event_id,
            latest.c.selected_index,
            latest.c.correct,
            latest.c.submitted_at,
        )
        .select_from(
            tasks.join(assignments).outerjoin(
                latest,
                and_(
                    latest.c.task_id == tasks.c.id,
                    latest.c.student_id == assignments.c.student_id,
                ),
            )
        )
        .where(
            tasks.c.course_id == course_id,
            tasks.c.version_number == number,
        )
    )
    if window is not None:
        query = query.where(tasks.c.created_at < window.window_end)
    if student_id is not None:
        query = query.where(assignments.c.student_id == student_id)
    return conn.execute(query).all()


def question_facts(snapshot, assignments_in_window):
    by_question = defaultdict(dict)
    for row in assignments_in_window:
        by_student = by_question[row.section_id, row.question_index]
        previous = by_student.get(row.student_id)
        if previous is None or (
            row.id is not None
            and (
                previous.id is None
                or (row.submitted_at, row.id) > (previous.submitted_at, previous.id)
            )
        ):
            by_student[row.student_id] = row

    questions = []
    concept_evidence = defaultdict(dict)
    for (section_id, index), learners in sorted(by_question.items()):
        question = question_in(snapshot, section_id, index)
        scored = [row for row in learners.values() if row.id is not None]
        counts = [0] * len(question["options"])
        for row in scored:
            counts[row.selected_index] += 1
        questions.append(
            {
                "section_id": section_id,
                "question_index": index,
                "question": question["question"],
                "options": question["options"],
                "option_counts": counts,
                "assigned": len(learners),
                "submitted": len(scored),
                "incorrect": sum(not row.correct for row in scored),
                "evidence_ids": sorted(row.event_id for row in scored),
            }
        )
        refs = set(question["chunk_ids"])
        for concept in snapshot["draft"]["concepts"]:
            if concept["section_id"] == section_id and refs.intersection(concept["chunk_ids"]):
                concept_evidence[section_id, concept["name"]].update(
                    (row.event_id, row.correct) for row in scored
                )

    weak = [
        {
            "section_id": section,
            "name": name,
            "submitted": len(evidence),
            "incorrect": sum(not correct for correct in evidence.values()),
            "evidence_ids": sorted(evidence),
        }
        for (section, name), evidence in sorted(concept_evidence.items())
        if not all(evidence.values())
    ]
    return questions, weak


def progress_snapshot(conn, course_id, actor_id, window):
    require_course_access(conn, actor_id, course_id, manage=True)
    number = window.course_version_number
    if number is None:
        number = conn.scalar(
            select(published.c.version_number).where(published.c.course_id == course_id)
        )
    fields = dict(window.model_dump(), course_id=course_id, course_version_number=number)
    if number is None:
        return ProgressSnapshot(
            **fields, course_version_id=None, status="pending_integration", facts=None
        )
    version = load_version(conn, course_id, number)
    rows = assigned_attempts(conn, course_id, number, window)
    assigned = {row.student_id for row in rows}
    submitted = {row.student_id for row in rows if row.id is not None}
    completed = submitted - {row.student_id for row in rows if row.id is None}
    incorrect = {row.student_id for row in rows if row.id is not None and not row.correct}
    questions, weak = question_facts(version.snapshot, rows)
    return ProgressSnapshot(
        **fields,
        course_version_id=version.run_id,
        status="ready",
        facts={
            "assigned": len(assigned),
            "submitted": len(submitted),
            "completed": len(completed),
            "incomplete": len(assigned - completed),
            "incorrect": len(incorrect),
            "attempt_rule": "last_valid_in_window",
            "evidence_ids": sorted({row.event_id for row in rows if row.id is not None}),
            "questions": questions,
            "weak_concepts": weak,
        },
    )


def learning_context(conn, course_id, student_id, window, *, current=False):
    require_student(conn, student_id, course_id)
    version = load_version(conn, course_id, window.course_version_number)
    # Current tutoring uses visible, committed attempts on the pinned version.
    # A wall-clock correction can put a committed attempt outside a timestamp window.
    rows = assigned_attempts(
        conn, course_id, version.number, None if current else window, student_id
    )
    return LearningContext(
        **dict(window.model_dump(), course_version_number=version.number),
        course_id=course_id,
        course_version_id=version.run_id,
        student_id=student_id,
        graph_revision=version.snapshot.get("graph_revision"),
        material_version_ids=version.snapshot["material_version_ids"],
        attempts=[
            {
                "task_id": row.task_id,
                "section_id": row.section_id,
                "question_index": row.question_index,
                "selected_index": row.selected_index,
                "correct": row.correct,
                "submitted_at": row.submitted_at,
                "event_id": row.event_id,
            }
            for row in sorted(
                (row for row in rows if row.id is not None),
                key=lambda row: (row.submitted_at, row.id),
            )
        ],
        pending_tasks=[
            dict(task_id=row.task_id, section_id=row.section_id, question_index=row.question_index)
            for row in sorted(rows, key=lambda row: row.task_id)
            if row.id is None
        ],
    )
