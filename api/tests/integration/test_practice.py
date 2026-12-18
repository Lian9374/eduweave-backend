from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, event, func, select
from test_authoring import lab, request_body  # noqa: F401
from test_materials import materials_sandbox  # noqa: F401

from eduweave import workflow_engine
from eduweave.agent_registry import run_agent
from eduweave.agent_tools import AgentContext
from eduweave.course_models import course_changes, course_members
from eduweave.identity import users
from eduweave.practice_models import learning_events, submissions, tasks


def publish(workspace, edit=None):
    client, engine, _, _, prefix, _, start = workspace
    run_id, path, row = start()
    if edit is not None:
        draft = next(
            item["payload"]["result"] for item in row["artifacts"] if item["node_key"] == "draft:2"
        )
        edit(draft)
        response = client.patch(
            prefix + f"/authoring-runs/{run_id}/draft",
            json={
                "state_version": row["state_version"],
                "draft_revision": row["draft_revision"],
                "draft": draft,
            },
        )
        assert response.status_code == 200
        row = response.json()
    assert client.post(path + "/approval", json=request_body(row)).status_code == 200
    workflow_engine.execute(engine, run_id)
    return client.get(prefix + "/published").json()


def make_task(client, prefix, learner_ids, number=1, *, section_id="section-1"):
    response = client.post(
        prefix + "/practice-tasks",
        json={
            "course_version_number": number,
            "section_id": section_id,
            "question_index": 0,
            "student_ids": learner_ids,
        },
    )
    assert response.status_code == 201, response.text
    return prefix + "/practice-tasks/" + response.json()["id"]


def window(number=1):
    instant = datetime.now(UTC)
    return {
        "course_version_number": number,
        "window_start": (instant - timedelta(days=1)).isoformat(),
        "window_end": (instant + timedelta(seconds=10)).isoformat(),
    }


def test_five_learners_attempts_and_management(lab):  # noqa: F811
    client, engine, sign_in, course, prefix, _, _ = lab
    publish(lab)
    teacher_id = UUID(client.get("/api/v1/me").json()["id"])
    sign_in("student")
    first_id = client.get("/api/v1/me").json()["id"]
    extra = []
    password = "fixture-only-local-password"

    def login(email):
        client.cookies.clear()
        response = client.post("/api/v1/auth/login", json={"email": email, "password": password})
        assert response.status_code == 200

    try:
        for _ in range(4):
            email = f"practice-{uuid4().hex}@example.com"
            client.cookies.clear()
            assert (
                client.post(
                    "/api/v1/auth/register",
                    json={
                        "email": email,
                        "password": password,
                    },
                ).status_code
                == 201
            )
            login(email)
            extra.append((email, client.get("/api/v1/me").json()["id"]))
            sign_in("teacher")
            assert client.post(prefix + "/members", json={"email": email}).status_code == 201

        path = make_task(client, prefix, [first_id, *(account_id for _, account_id in extra)])
        sign_in("outsider")
        assert (
            client.post(
                path + "/submissions",
                json={
                    "idempotency_key": str(uuid4()),
                    "selected_index": 1,
                },
            ).status_code
            == 404
        )
        sign_in("student")
        initial = client.get(path).json()
        assert "correct_index" not in initial and "last_submission" not in initial

        payload = {"idempotency_key": str(uuid4()), "selected_index": 1}
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(
                pool.map(
                    lambda _: client.post(path + "/submissions", json=payload),
                    range(2),
                )
            )
        assert sorted(reply.status_code for reply in replies) == [200, 201]
        assert replies[0].json() == replies[1].json()
        assert (
            client.post(
                path + "/submissions",
                json={
                    **payload,
                    "selected_index": 0,
                },
            ).status_code
            == 409
        )
        for index, (email, _) in enumerate(extra):
            login(email)
            if index == 2:
                assert (
                    client.post(
                        path + "/submissions",
                        json={
                            "idempotency_key": str(uuid4()),
                            "selected_index": 1,
                        },
                    ).status_code
                    == 201
                )
            answer = client.post(
                path + "/submissions",
                json={
                    "idempotency_key": str(uuid4()),
                    "selected_index": int(index < 2),
                },
            )
            assert answer.status_code == 201
            assert answer.json()["correct"] == (index >= 2)

        with engine.connect() as conn:
            task_id = UUID(path.rsplit("/", 1)[-1])
            assert (
                conn.scalar(
                    select(func.count())
                    .select_from(submissions)
                    .where(submissions.c.task_id == task_id)
                )
                == 6
            )
            assert (
                conn.scalar(
                    select(func.count())
                    .select_from(learning_events.join(submissions))
                    .where(submissions.c.task_id == task_id)
                )
                == 6
            )
        sign_in("student")
        params = window()
        assert client.get(prefix + "/progress", params=params).status_code == 403
        personal = client.get(prefix + "/learning-context", params=params).json()
        assert personal["student_id"] == first_id
        assert len(personal["attempts"]) == 1
        assert personal["attempts"][0]["event_id"] == replies[0].json()["event_id"]
        sign_in("teacher")
        stats = client.get(prefix + "/progress", params=params).json()
        facts = stats["facts"]
        assert (
            facts["assigned"],
            facts["submitted"],
            facts["completed"],
            facts["incomplete"],
            facts["incorrect"],
        ) == (5, 5, 5, 0, 3)
        assert facts["questions"][0]["option_counts"] == [2, 3]
        assert facts["weak_concepts"][0]["incorrect"] == 3
        assert len(facts["questions"][0]["evidence_ids"]) == 5
        from_agent = run_agent(
            engine, AgentContext(teacher_id, course), "management.progress", params
        )
        assert from_agent.result.model_dump(mode="json") == stats and not from_agent.model_calls
        before_attempts = dict(
            params,
            window_end=(datetime.now(UTC) - timedelta(days=2)).isoformat(),
            window_start=(datetime.now(UTC) - timedelta(days=3)).isoformat(),
        )
        assert (
            client.get(prefix + "/progress", params=before_attempts).json()["facts"]["assigned"]
            == 0
        )
        print(
            "S12 progress: 5 assigned, 5 submitted, 5 complete, 0 incomplete, "
            "3 incorrect, option counts [2, 3], 6 persisted events"
        )
    finally:
        with engine.begin() as conn:
            conn.execute(delete(tasks).where(tasks.c.course_id == course))
            ids = [UUID(account_id) for _, account_id in extra]
            conn.execute(delete(course_members).where(course_members.c.user_id.in_(ids)))
            conn.execute(delete(course_changes).where(course_changes.c.target_user_id.in_(ids)))
            conn.execute(delete(users).where(users.c.id.in_(ids)))


def test_historical_question_and_feedback_with_atomic_events(lab):  # noqa: F811
    client, engine, sign_in, _, prefix, _, _ = lab
    original = publish(lab)
    sign_in("student")
    learner = client.get("/api/v1/me").json()["id"]
    sign_in("teacher")
    path = make_task(client, prefix, [learner])

    def edit(draft):
        item = draft["sections"][0]["practices"][0]
        item.update(question="A changed V2 question", correct_index=1)

    assert publish(lab, edit)["version"] == 2
    sign_in("student")
    version_one_question = original["draft"]["sections"][0]["practices"][0]["question"]
    assert client.get(path).json()["question"] == version_one_question
    original_answer = {"idempotency_key": str(uuid4()), "selected_index": 0}

    def fail_event(_conn, _cursor, statement, _params, _context, _many):
        if statement.startswith("INSERT INTO practice_learning_events"):
            raise RuntimeError("simulated event write failure")

    event.listen(engine, "before_cursor_execute", fail_event)
    try:
        with pytest.raises(RuntimeError, match="simulated event write failure"):
            client.post(path + "/submissions", json=original_answer)
    finally:
        event.remove(engine, "before_cursor_execute", fail_event)
    assert "last_submission" not in client.get(path).json()
    retry = client.post(path + "/submissions", json=original_answer)
    assert retry.status_code == 201 and retry.json()["correct"]
    note = client.post(
        prefix + "/feedback",
        json={
            "course_version_number": 1,
            "section_id": "section-1",
            "message": "More examples, please.",
        },
    )
    assert note.status_code == 201
    assert client.get(prefix + "/feedback").json()[0]["version_number"] == 1
    sign_in("outsider")
    assert client.get(prefix + "/feedback").status_code == 404
    sign_in("teacher")
    assert client.get(prefix + "/feedback").status_code == 403
    assert client.get(prefix + "/progress", params=window(1)).json()["facts"]["submitted"] == 1
    assert client.get(prefix + "/progress", params=window(2)).json()["facts"]["submitted"] == 0
