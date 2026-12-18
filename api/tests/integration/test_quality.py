import json
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID, uuid4

from test_authoring import lab, request_body  # noqa: F401
from test_materials import materials_sandbox  # noqa: F401
from test_practice import make_task, publish, window

from eduweave import workflow_engine

QUESTION = "独立部署是否要求每个应用使用独立的物理数据库？"
OPTIONS = ["部署边界和数据边界应分别判断", "只要能独立部署就必须分库"]
EXPLANATION = "例如两个服务可以独立发布但暂时共享数据库。拆库需要单独验证数据所有权和迁移成本。"


def ok(response, expected=200):
    assert response.status_code == expected, response.text
    return response.json()


def test_wf03_quality_revision_and_preserved_history(lab, monkeypatch):  # noqa: F811
    client, engine, sign_in, course, prefix, _, _ = lab
    monkeypatch.delenv("AGENT_MODEL", raising=False)
    monkeypatch.delenv("AGENT_URL", raising=False)
    endpoint = prefix + "/quality/reports"

    def edit(draft):
        section = draft["sections"][0]
        section["practices"][0].update(
            question=QUESTION,
            options=OPTIONS,
            correct_index=0,
            explanation=EXPLANATION,
        )

    original = publish(lab, edit)
    window_input = window()
    empty = ok(client.post(endpoint, json=window_input), 201)
    assert empty["status"] == "insufficient"
    assert empty["items"] == [] and empty["snapshot"]["facts"]["submitted"] == 0

    sign_in("student")
    first_id = ok(client.get("/api/v1/me"))["id"]
    chat = ok(client.post(prefix + "/learning/conversations"), 201)
    password = "fixture-only-local-password"

    def login(credentials):
        client.cookies.clear()
        ok(client.post("/api/v1/auth/login", json=credentials))

    learners = []
    for _ in range(4):
        email = f"quality-{uuid4().hex}@example.com"
        account = {"email": email, "password": password}
        sign_in("teacher")
        client.cookies.clear()
        ok(client.post("/api/v1/auth/register", json=account), 201)
        sign_in("teacher")
        learners.append(
            (account, ok(client.post(prefix + "/members", json={"email": email}), 201)["user_id"])
        )

    task = make_task(client, prefix, [first_id, *(student for _, student in learners)])

    def submit(option):
        return ok(
            client.post(
                task + "/submissions",
                json={
                    "selected_index": option,
                    "idempotency_key": str(uuid4()),
                },
            ),
            201,
        )

    sign_in("student")
    original_score = submit(1)
    assert client.get(endpoint + "/" + empty["id"]).status_code == 403
    scores = [original_score]
    for i, (account, _) in enumerate(learners):
        login(account)
        scores.append(submit(1 if i < 2 else 0))

    sign_in("teacher")
    report = ok(client.post(endpoint, json=window()), 201)
    assert report["status"] == "ready"
    assert ok(client.get(endpoint + "/" + empty["id"])) == empty
    (item,) = report["items"]
    assert item["question"]["options"] == OPTIONS
    assert item["question"]["option_counts"] == [2, 3]
    assert item["question"]["submitted"] == 5 and item["question"]["incorrect"] == 3
    assert item["distractor_index"] == 1
    assert {sample["event_id"] for sample in item["samples"]} == {
        score["event_id"] for score in scores
    }
    assert client.get(item["sources"][0]["url"]).content.startswith(b"%PDF-")
    report_url = endpoint + "/" + report["id"]
    action = report_url + "/items/1/runs"
    assert (
        client.post(report_url + "/items/100/runs", json={"request_key": str(uuid4())}).status_code
        == 404
    )

    def generate(key):
        return client.post(action, json={"request_key": key})

    first_key = str(uuid4())
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(lambda _: generate(first_key), range(2)))
    assert sorted(reply.status_code for reply in replies) == [200, 201]
    refused_id = replies[0].json()["run_id"]
    assert replies[1].json()["run_id"] == refused_id
    assert generate(str(uuid4())).status_code == 409

    def waiting(run_id):
        workflow_engine.execute(engine, UUID(run_id))
        run_endpoint = prefix + "/runs/" + run_id
        view = ok(client.get(run_endpoint))
        assert view["status"] == "WAITING_FOR_APPROVAL", view
        return run_endpoint, view

    denied_url, denied = waiting(refused_id)
    ok(client.post(denied_url + "/approval", json=request_body(denied, "reject")))
    assert ok(client.get(prefix + "/published")) == original
    assert ok(generate(first_key))["run_id"] == refused_id
    assert ok(client.get(denied_url))["artifacts"] == denied["artifacts"]
    run_id = ok(generate(str(uuid4())), 201)["run_id"]
    assert run_id != refused_id
    run_url, review = waiting(run_id)
    assert len(ok(client.get(action))) == 2
    artifact = next(a["payload"] for a in review["artifacts"] if a["node_key"] == "draft:1")
    patch = artifact["patch"]
    assert patch["report_id"] == report["id"] and patch["item_number"] == 1
    assert patch["before"]["practices"][0]["question"] == QUESTION
    assert EXPLANATION in patch["after"]["example"]
    assert artifact["result"]["sections"][1] == original["draft"]["sections"][1]
    assert (
        next(a for a in review["artifacts"] if a["node_key"] == "review:1")["payload"]["result"][
            "verdict"
        ]
        == "pass"
    )
    assert (
        client.post(
            run_url + "/approval", json=dict(request_body(review), state_version=1)
        ).status_code
        == 409
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(
            pool.map(
                lambda _: client.post(run_url + "/approval", json=request_body(review)), range(2)
            )
        )
    assert sorted(reply.status_code for reply in replies) == [200, 409]
    workflow_engine.execute(engine, UUID(run_id))
    newer = ok(client.get(prefix + "/published"))
    assert newer["version"] == 2
    assert newer["draft"]["sections"][0] == patch["after"]
    diff = ok(client.get(prefix + "/quality/versions/2/difference"))
    assert diff["patch"] == patch
    assert diff["diff"]["modified_sections"] == [{"section_id": "section-1", "fields": ["example"]}]
    assert ok(client.get(report_url)) == report
    assert ok(client.get(prefix + "/versions/1")) == original

    sign_in("student")
    current = ok(client.get(prefix + "/published"))
    assert current["version"] == 2 and "improvement" not in current
    assert "correct_index" not in current["draft"]["sections"][0]["practices"][0]
    old = ok(client.get(task))
    assert old["version_number"] == 1 and old["question"] == QUESTION
    assert old["last_submission"]["id"] == original_score["id"]
    assert old["last_submission"]["correct"] is False
    assert ok(client.get(prefix + "/learning/conversations/" + chat["id"]))["version_number"] == 1
    print(
        json.dumps(
            {
                "course": str(course),
                "report": report["id"],
                "result": [5, 3],
                "rejected": refused_id,
                "published_run": run_id,
                "publication": 2,
            }
        )
    )
