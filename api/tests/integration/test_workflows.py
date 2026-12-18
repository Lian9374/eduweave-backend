from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from uuid import UUID

import psycopg
import pytest
from psycopg.rows import dict_row
from sqlalchemy import func, select, text, update
from test_courses import create_course, sandbox  # noqa: F401

from eduweave import workflow_engine as engine_service
from eduweave import workflow_store as store
from eduweave.main import app
from eduweave.workflow_models import approvals, artifacts, events, runs


@pytest.fixture
def workflow(sandbox, monkeypatch):  # noqa: F811
    client, act_as, emails, ids = sandbox
    monkeypatch.setenv("WORKFLOW_DEMO_ENABLED", "true")
    act_as("a")
    course = create_course(client, "Workflow integration")
    path = f"/api/v1/courses/{course}/runs"
    engine = app.state.db

    def start(mode="success"):
        response = client.post(path, json={"mode": mode, "label": "fixture"})
        assert response.status_code == 201
        run_id = response.json()["run_id"]
        return UUID(run_id), f"{path}/{run_id}"

    try:
        yield client, act_as, emails, ids, course, engine, start
    finally:
        with engine.begin() as conn:
            run_ids = [
                str(i)
                for i in conn.scalars(
                    select(runs.c.id).where(
                        runs.c.course_id == UUID(course),
                    )
                )
            ]
            for table in ("checkpoint_writes", "checkpoint_blobs", "checkpoints"):
                conn.execute(
                    text(
                        f"DELETE FROM workflow_checkpoint.{table} WHERE thread_id = ANY(:run_ids)"
                    ),
                    {"run_ids": run_ids},
                )


def command(client, path, endpoint, **values):
    data = {"state_version": client.get(path).json()["state_version"], **values}
    return client.post(path + "/" + endpoint, json=data)


def run(engine, run_id):
    with engine.connect() as conn:
        return store.load(conn, run_id)


def make_due(engine, run_id):
    with engine.begin() as conn:
        conn.execute(
            update(runs)
            .where(runs.c.id == run_id)
            .values(
                available_at=func.clock_timestamp() - timedelta(seconds=1),
            )
        )


def test_approval_timeout_retry_and_same_run_recovery(workflow):
    client, _, _, _, _, engine, start = workflow
    for mode, timeouts in (("retry_once", 1), ("recover", 4)):
        run_id, path = start(mode)
        engine_service.execute(engine, run_id)
        waiting = client.get(path).json()
        assert waiting["status"] == "WAITING_FOR_APPROVAL" and waiting["checkpoint_id"]
        assert command(client, path, "approval", action="approve").status_code == 200
        for count in range(timeouts):
            engine_service.execute(engine, run_id)
            state = run(engine, run_id)
            assert state.status == ("FAILED" if count == 3 else "PENDING")
            make_due(engine, run_id)
        if mode == "recover":
            resumed = command(client, path, "resume")
            assert resumed.status_code == 200 and resumed.json()["run_id"] == str(run_id)
        engine_service.execute(engine, run_id)
        engine_service.execute(engine, run_id)
        done = client.get(path).json()
        assert done["status"] == "COMPLETED"
        assert sorted(item["node_key"] for item in done["artifacts"]) == [
            "finish:0",
            "prepare:0",
            "review:0",
        ]
        assert [item["status"] for item in done["attempts"] if item["node_key"] == "finish:0"] == [
            *(["TIMED_OUT"] * timeouts),
            "SUCCEEDED",
        ]
        stream = client.get(path + "/events", headers={"Last-Event-ID": "3"})
        ids = [int(line[4:]) for line in stream.text.splitlines() if line.startswith("id: ")]
        assert ids == list(range(4, done["event_seq"] + 1))
        assert client.get(path + "/events", headers={"Last-Event-ID": "9999"}).status_code == 409


def test_concurrent_claim_stale_writer_and_checkpoint_lag(workflow):
    client, _, _, _, _, engine, start = workflow
    run_id, path = start()
    with ThreadPoolExecutor(max_workers=2) as pool:
        tokens = list(pool.map(lambda _: store.claim(engine, run_id), range(2)))
    assert sum(token is not None for token in tokens) == 1
    token = next(token for token in tokens if token is not None)
    number, already, _ = store.begin_node(engine, run_id, token, "prepare:0")
    store.finish_node(engine, run_id, token, "prepare:0", number, already, {"label": "fixture"})
    store.begin_node(engine, run_id, token, "review:0")
    assert run(engine, run_id).checkpoint_id is None
    with engine.begin() as conn:
        conn.execute(
            update(runs)
            .where(runs.c.id == run_id)
            .values(
                lease_until=func.clock_timestamp() - timedelta(seconds=1),
            )
        )
    assert store.claim(engine, run_id) != token
    with pytest.raises(store.LeaseLost):
        store.finish_node(engine, run_id, token, "review:0", 1, 0, {"decision": "late"})
    url = engine.url.set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(url, autocommit=True, row_factory=dict_row) as conn:
        stale = engine_service.FencedSaver(conn, run_id, token)
        with pytest.raises(store.LeaseLost):
            stale.write(lambda: pytest.fail("Stale checkpoint writer reached its write"))
    with engine.begin() as conn:
        conn.execute(
            update(runs)
            .where(runs.c.id == run_id)
            .values(
                lease_until=func.clock_timestamp() - timedelta(seconds=1),
            )
        )
    engine_service.execute(engine, run_id)
    state = client.get(path).json()
    assert state["status"] == "WAITING_FOR_APPROVAL"
    assert [(a["node_key"], a["status"]) for a in state["attempts"]] == [
        ("prepare:0", "SUCCEEDED"),
        ("review:0", "LOST"),
    ]
    with engine.connect() as conn:
        assert (
            conn.scalar(
                select(func.count()).select_from(artifacts).where(artifacts.c.run_id == run_id)
            )
            == 1
        )
        assert (
            conn.scalar(
                select(func.count())
                .select_from(events)
                .where(
                    events.c.run_id == run_id,
                    events.c.kind == "artifact_reused",
                )
            )
            == 1
        )


def test_approval_cancel_race_permissions_and_rejection(workflow):
    client, act_as, emails, ids, course, engine, start = workflow
    run_id, path = start()
    engine_service.execute(engine, run_id)
    version = run(engine, run_id).state_version
    assert (
        client.post(f"/api/v1/courses/{course}/members", json={"email": emails["b"]}).status_code
        == 201
    )
    for user, status in (("b", 403), ("other_teacher", 404), ("admin", 404)):
        act_as(user)
        assert client.get(path).status_code == status
        assert client.get(path + "/events").status_code == status
        assert (
            client.post(
                path + "/approval", json={"action": "approve", "state_version": version}
            ).status_code
            == status
        )
    act_as("a")

    def race(action):
        endpoint = "cancel" if action == "cancel" else "approval"
        payload = {"state_version": version}
        if endpoint == "approval":
            payload["action"] = action
        return client.post(path + "/" + endpoint, json=payload).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        result = list(pool.map(race, ("approve", "cancel")))
    assert sorted(result) == [200, 409]
    with engine.connect() as conn:
        assert conn.scalar(
            select(func.count()).select_from(approvals).where(approvals.c.run_id == run_id)
        ) == (0 if result[1] == 200 else 1)
    engine_service.execute(engine, run_id)
    assert run(engine, run_id).status == ("CANCELLED" if result[1] == 200 else "COMPLETED")

    rejected, rejected_path = start()
    engine_service.execute(engine, rejected)
    assert command(client, rejected_path, "approval", action="reject").status_code == 200
    assert run(engine, rejected).error_code == "approval_rejected"
    assert command(client, rejected_path, "resume").status_code == 409


def test_cancel_running_node_fences_its_late_artifact(workflow, monkeypatch):
    client, _, _, _, _, engine, start = workflow
    run_id, path = start("slow_finish")
    engine_service.execute(engine, run_id)
    assert command(client, path, "approval", action="approve").status_code == 200
    entered, release = Event(), Event()

    def pause(_):
        entered.set()
        assert release.wait(15)

    monkeypatch.setattr(engine_service, "sleep", pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        delivery = pool.submit(engine_service.execute, engine, run_id)
        try:
            assert entered.wait(15)
            assert command(client, path, "cancel").status_code == 200
        finally:
            release.set()
        delivery.result(15)
    result = client.get(path).json()
    assert result["status"] == "CANCELLED"
    assert "finish:0" not in {item["node_key"] for item in result["artifacts"]}
    assert result["attempts"][-1]["status"] == "CANCELLED"
    assert command(client, path, "approval", action="approve").status_code == 409
