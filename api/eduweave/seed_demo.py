import argparse
import json
from os import environ
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert

from eduweave.authoring_api import load_version
from eduweave.course_models import course_members, courses
from eduweave.database import database_engine
from eduweave.demo_curriculum import CONSISTENCY, DEPLOYMENT, TRANSACTIONS
from eduweave.identity import password_hash, users
from eduweave.practice_models import assignments, feedback, learning_events, submissions, tasks
from eduweave.practice_service import question_in
from eduweave.workflow_models import runs

TEACHER = "teacher@example.invalid"
DEMO_ACCOUNTS = {
    TEACHER: "teacher",
    "admin@example.invalid": "admin",
    **{f"learner-{letter}@example.invalid": "student" for letter in "abcdef"},
}


def demo_id(label):
    return uuid5(NAMESPACE_URL, f"eduweave.local/demo/v1/{label}")


def upsert_fixture(conn, table, **values):
    conn.execute(insert(table).values(**values).on_conflict_do_nothing())


def account_ids(conn, password):
    existing = {
        row.email: row
        for row in conn.execute(
            select(users.c.email, users.c.id, users.c.role).where(users.c.email.in_(DEMO_ACCOUNTS))
        )
    }
    ids = {}
    for email, role in DEMO_ACCOUNTS.items():
        if previous := existing.get(email):
            if previous.role != role:
                raise SystemExit(f"Existing demo account has an unexpected role: {email}")
            ids[email] = previous.id
        else:
            ids[email] = conn.scalar(
                insert(users)
                .values(email=email, role=role, password_hash=password_hash.hash(password))
                .returning(users.c.id)
            )
    return ids


def learner(ids, letter):
    return ids[f"learner-{letter}@example.invalid"]


def prepare(conn, ids):
    catalog = (
        (
            "architecture",
            "Software Architecture Fundamentals",
            "从模块化单体到微服务 · 合成演示课程",
            "abdef",
        ),
        ("boundary", "Software Architecture Sandbox", "课程边界演示 · 合成课程", "c"),
    )
    course_ids = {}
    for slug, title, description, roster in catalog:
        course_id = demo_id(slug)
        upsert_fixture(conn, courses, id=course_id, title=title, description=description)
        upsert_fixture(
            conn, course_members, course_id=course_id, user_id=ids[TEACHER], role="teacher"
        )
        for letter in roster:
            upsert_fixture(
                conn,
                course_members,
                course_id=course_id,
                user_id=learner(ids, letter),
                role="student",
            )
        course_ids[slug] = course_id
    return course_ids


def seed_activity(conn, course_id, ids):
    conn.execute(select(courses.c.id).where(courses.c.id == course_id).with_for_update())
    roster = dict(
        conn.execute(
            select(course_members.c.user_id, course_members.c.role).where(
                course_members.c.course_id == course_id, course_members.c.removed_at.is_(None)
            )
        ).all()
    )
    if roster.get(ids[TEACHER]) != "teacher" or any(
        roster.get(learner(ids, letter)) != "student" for letter in "abdef"
    ):
        raise SystemExit("The course must contain the demo teacher and learners A/B/D/E/F.")
    publication = load_version(conn, course_id, 1)
    workflow_input = conn.scalar(select(runs.c.input).where(runs.c.id == publication.run_id))
    if not workflow_input.get("demo_curriculum"):
        raise SystemExit(
            "Publish V1 using the architecture demo curriculum before seeding activity."
        )
    outcome = {
        "course_id": course_id,
        "task_ids": {},
        "submission_ids": [],
        "event_ids": [],
        "feedback_ids": [],
    }
    plan = (
        (DEPLOYMENT, "abdef", {"a": 1, "b": 0, "d": 1, "e": 1, "f": 0}),
        (TRANSACTIONS, "ab", {"a": 1, "b": 0}),
        (CONSISTENCY, "ab", {}),
    )
    for lesson, letters, answers in plan:
        question = question_in(publication.snapshot, lesson, 0)
        task_id = demo_id(f"{course_id}/{lesson}")
        upsert_fixture(
            conn,
            tasks,
            id=task_id,
            course_id=course_id,
            version_number=1,
            section_id=lesson,
            question_index=0,
            created_by=ids[TEACHER],
        )
        outcome["task_ids"][lesson] = task_id
        for letter in letters:
            student = learner(ids, letter)
            upsert_fixture(conn, assignments, task_id=task_id, student_id=student)
            if letter not in answers:
                continue
            selected = answers[letter]
            submission = demo_id(f"{task_id}/{letter}/answer")
            event = demo_id(f"{task_id}/{letter}/event")
            upsert_fixture(
                conn,
                submissions,
                id=submission,
                task_id=task_id,
                student_id=student,
                idempotency_key=submission,
                selected_index=selected,
                correct=selected == question["correct_index"],
            )
            upsert_fixture(
                conn, learning_events, id=event, submission_id=submission, kind="practice_submitted"
            )
            outcome["submission_ids"].append(submission)
            outcome["event_ids"].append(event)

    for letter, message in (
        ("a", "演示反馈：想再看一个共享数据库但独立发布的对比例子。"),
        ("b", "演示反馈：建议用订单和库存画出两个独立提交点。"),
    ):
        feedback_id = demo_id(f"{course_id}/{letter}/feedback")
        upsert_fixture(
            conn,
            feedback,
            id=feedback_id,
            course_id=course_id,
            version_number=1,
            section_id=DEPLOYMENT,
            student_id=learner(ids, letter),
            message=message,
        )
        outcome["feedback_ids"].append(feedback_id)
    return outcome


def main() -> None:
    parser = argparse.ArgumentParser(description="Initialize data in an isolated EduWeave demo.")
    stage = parser.add_mutually_exclusive_group()
    stage.add_argument("--prepare", action="store_true", help="Create the two demo course shells.")
    stage.add_argument(
        "--activity", type=UUID, metavar="COURSE_ID", help="Seed synthetic V1 activity."
    )
    args = parser.parse_args()
    if environ.get("EDUWEAVE_DEMO_SEED", "").lower() != "true":
        raise SystemExit("Set EDUWEAVE_DEMO_SEED=true only for an isolated demo or test database.")
    password = environ.get("EDUWEAVE_DEMO_PASSWORD", "")
    if not 15 <= len(password) <= 128:
        raise SystemExit(
            "Set EDUWEAVE_DEMO_PASSWORD to a local demo password of 15–128 characters."
        )

    engine = database_engine()
    try:
        with engine.begin() as conn:
            conn.execute(text("SELECT pg_advisory_xact_lock(4831501)"))
            ids = account_ids(conn, password)
            output = {"accounts": ids}
            if args.prepare:
                output["courses"] = prepare(conn, ids)
            if args.activity:
                output["activity"] = seed_activity(conn, args.activity, ids)
    finally:
        engine.dispose()
    print(json.dumps(output, default=str, sort_keys=True))


if __name__ == "__main__":
    main()
