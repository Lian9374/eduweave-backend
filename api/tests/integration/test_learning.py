import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from os import environ
from uuid import uuid4

from sqlalchemy import update
from test_authoring import lab  # noqa: F401
from test_materials import materials_sandbox  # noqa: F401
from test_practice import make_task, publish

from eduweave import graph
from eduweave.agent_models import FakeModel, ModelUnavailable
from eduweave.practice_models import submissions

QUESTION = "为什么拆分微服务后数据一致性更难管理？"


def ok(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def test_wf02_paths_private_history_and_degraded_services(lab, monkeypatch):  # noqa: F811
    client, _, sign_in, course, prefix, version_ids, start = lab
    monkeypatch.delenv("AGENT_MODEL", raising=False)
    monkeypatch.delenv("AGENT_URL", raising=False)
    index = ok(client.get(f"/api/v1/material-versions/{version_ids[0]}/index"))["id"]
    source_id = f"{index}:1:1"
    graphs = prefix + "/graphs"
    ok(client.post(graphs, json={}), 201)
    edge = {"concept_id": "consistency", "prerequisite_id": "local"}
    concepts = [{"id": "consistency", "name": "数据一致性"}, {"id": "local", "name": "本地事务"}]
    ok(
        client.put(
            graphs + "/1",
            json={
                "edit_version": 1,
                "chapters": [],
                "concepts": concepts,
                "edges": [edge],
                "sources": [{"concept_id": "local", "chunk_id": source_id}],
            },
        )
    )
    ok(client.post(graphs + "/1/approve", json={"edit_version": 2}))
    if environ.get("EDUWEAVE_TEST_NEO4J") == "1":
        ok(client.post(graphs + "/1/rebuild"))
        assert graph.projected_prerequisites(course, 1) == [edge]
    else:
        monkeypatch.setattr(graph, "projected_prerequisites", lambda *_: [edge])

    def edit(draft):
        draft["sections"].append(
            dict(
                draft["sections"][0],
                id="cross-service",
                title="跨服务一致性案例",
            )
        )
        draft["concepts"] = [
            {"name": name, "section_id": section, "chunk_ids": [source_id]}
            for name, section in [("本地事务", "section-1"), ("数据一致性", "cross-service")]
        ]

    publication = publish((*lab[:-1], lambda: start(1)), edit)
    assert publication["graph_revision"] == 1
    expected = publication["draft"]["sections"][0]["practices"][0]["correct_index"]
    sign_in("student")
    a = ok(client.get("/api/v1/me"))["id"]
    sign_in("outsider")
    outsider = ok(client.get("/api/v1/me"))
    learning = prefix + "/learning"
    assert client.get(learning).status_code == 404
    sign_in("teacher")
    ok(client.post(prefix + "/members", json={"email": outsider["email"]}), 201)
    task = make_task(client, prefix, [a, outsider["id"]])
    task_id = task.rsplit("/", 1)[-1]
    advanced = make_task(client, prefix, [a, outsider["id"]], section_id="cross-service")
    advanced_id = advanced.rsplit("/", 1)[-1]

    def ask(conversation, after=0, question=QUESTION):
        return client.post(
            learning + f"/conversations/{conversation}/turns",
            json={"question": question, "after_turn": after},
        )

    def submit(selected_index):
        return ok(
            client.post(
                task + "/submissions",
                json={
                    "selected_index": selected_index,
                    "idempotency_key": str(uuid4()),
                },
            ),
            201,
        )

    sign_in("student")
    intro = ok(client.post(learning + "/conversations"), 201)["id"]
    no_history = ok(
        ask(intro, question="Explain the atomic database transaction commit and rollback"), 201
    )
    assert no_history["path"]["kind"] == "diagnostic"
    assert no_history["path"]["task_id"] in [task_id, advanced_id]
    assert no_history["path"]["event_ids"] == []
    assert no_history["answer"]["sources"][0]["chunk_id"] == source_id
    score_a = submit(1 - expected)
    follow_a = ok(client.post(learning + "/practice/" + score_a["id"]))
    assert follow_a["correct"] is False
    assert follow_a["trace"][1]["mode"] == "fake"
    assert follow_a["path"]["event_ids"] == [score_a["event_id"]]
    chat_a = ok(client.post(learning + "/conversations"), 201)["id"]
    score_time = datetime.fromisoformat(score_a["submitted_at"])
    with client.app.state.db.begin() as conn:
        conn.execute(
            update(submissions).where(submissions.c.id == score_a["id"])
            .values(submitted_at=score_time + timedelta(days=1))
        )
    try:
        a1 = ok(ask(chat_a), 201)
    finally:
        with client.app.state.db.begin() as conn:
            conn.execute(
                update(submissions).where(submissions.c.id == score_a["id"])
                .values(submitted_at=score_time)
            )
    assert a1["path"]["kind"] == "review"
    assert "本地事务" in a1["path"]["recommendation"]
    assert a1["path"]["task_id"] == task_id
    assert a1["path"]["event_ids"] == [score_a["event_id"]]
    assert a1["path"]["graph_revision"] == 1
    assert a1["path"]["concept_ids"] == ["consistency", "local"]

    sign_in("outsider")
    assert client.get(learning + f"/conversations/{chat_a}").status_code == 404
    assert ask(chat_a, after=1).status_code == 404
    for method in (client.get, client.post):
        assert method(learning + "/practice/" + score_a["id"]).status_code == 404
    assert ok(client.get(learning))["conversations"] == []
    assert ok(client.get(learning + "/observatory")) == []
    score_b = submit(expected)
    chat_b = ok(client.post(learning + "/conversations"), 201)["id"]
    b1 = ok(ask(chat_b), 201)
    assert b1["path"]["kind"] == "advance"
    assert b1["path"]["event_ids"] == [score_b["event_id"]]
    assert "数据一致性" in b1["path"]["recommendation"]
    assert b1["path"]["task_id"] == advanced_id

    sign_in("student")
    improved = submit(expected)
    original_complete = FakeModel.complete

    def fail_evaluation(self, task, messages, timeout):
        if task == "evaluation.practice":
            raise ModelUnavailable
        return original_complete(self, task, messages, timeout)

    with monkeypatch.context() as offline:
        offline.setattr(FakeModel, "complete", fail_evaluation)
        feedback_response = ok(client.post(learning + "/practice/" + improved["id"]))
    assert feedback_response["correct"] is True
    assert feedback_response["trace"][1]["status"] == "unavailable"
    assert feedback_response["feedback"]["explanation"] == improved["explanation"]
    assert feedback_response["path"]["kind"] == "advance"
    assert ok(client.get(learning + "/practice/" + improved["id"])) == feedback_response
    assert ok(client.post(learning + "/practice/" + improved["id"])) == feedback_response
    assert ok(client.get(task))["last_submission"]["correct"] is True
    a2 = ok(ask(chat_a, after=1), 201)
    assert a2["path"]["kind"] == "advance"
    assert a2["path"]["event_ids"] == [improved["event_id"]]
    assert a2["path"]["task_id"] == advanced_id
    assert client.get(a2["path"]["sources"][0]["url"]).content.startswith(b"%PDF-")

    with monkeypatch.context() as offline:
        if environ.get("EDUWEAVE_TEST_NEO4J") == "1":
            offline.setenv("NEO4J_URL", "http://127.0.0.1:1")
        else:
            offline.setattr(graph, "projected_prerequisites", lambda *_: None)
        degraded = ok(ask(chat_a, after=2, question="Explain the atomic database rollback"), 201)
        assert degraded["path"]["kind"] == "deferred"
        assert degraded["path"]["graph_status"] == "unavailable"
        assert degraded["path"]["event_ids"] == []
        assert degraded["answer"]["status"] == "answered"
        assert client.get(task).status_code == 200

    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(
            pool.map(lambda _: ask(chat_a, after=3, question="那它为什么重要？"), range(2))
        )
    assert sorted(reply.status_code for reply in replies) == [201, 409]
    assert ok(client.get(learning + f"/conversations/{chat_a}"))["turn_count"] == 4
    assert ok(client.get(learning))["path"]["graph_status"] == "ready"
    activity = ok(client.get(learning + "/observatory"))
    assert {entry["kind"] for entry in activity} == {"practice", "conversation"}
    assert all("question" not in entry and "answer" not in entry for entry in activity)
    assert client.get(learning + f"/conversations/{chat_b}").status_code == 404
    print(
        json.dumps(
            {
                "course": str(course),
                "version": 1,
                "graph_revision": 1,
                "model": "fake",
                "question": QUESTION,
                "a": a1["path"]["kind"],
                "b": b1["path"]["kind"],
                "a_after_retry": a2["path"]["kind"],
                "event_ids": [score_a["event_id"], score_b["event_id"], improved["event_id"]],
            },
            ensure_ascii=False,
        )
    )
