"""Verify demo/v1 with the real Compose worker and SSE through the Web proxy."""

import argparse
import json
import os
import time
from http.cookiejar import CookieJar
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener


def read_events(stream):
    number = None
    data = None
    for raw in stream:
        line = raw.decode().strip()
        if line.startswith("id: "):
            number = int(line[4:])
        elif line.startswith("data: "):
            data = json.loads(line[6:])
        elif not line and number is not None and data is not None:
            yield number, data
            number, data = None, None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", default="http://127.0.0.1:55180")
    args = parser.parse_args()
    browser = build_opener(HTTPCookieProcessor(CookieJar()))

    def request(path, data=None):
        encoded = json.dumps(data).encode() if data is not None else None
        req = Request(
            args.api + "/api/v1" + path, data=encoded, headers={"Content-Type": "application/json"}
        )
        with browser.open(req, timeout=15) as response:
            return json.load(response)

    request(
        "/auth/login",
        {"email": "teacher@example.invalid", "password": os.environ["EDUWEAVE_DEMO_PASSWORD"]},
    )
    course = request("/courses", {"title": "S09 workflow verification"})
    collection = f"/courses/{course['id']}/runs"

    def create(mode):
        run = request(collection, {"label": mode, "mode": mode})
        assert run["status"] == "PENDING"
        return collection + "/" + run["run_id"]

    def wait(path, expected, node=None):
        deadline = time.monotonic() + 95
        while time.monotonic() < deadline:
            state = request(path)
            if state["status"] == expected and (node is None or state["current_node"] == node):
                return state
            time.sleep(0.25)
        raise AssertionError(f"Expected {expected} for {path}; last state {state['status']}")

    def command(path, suffix, state, **data):
        result = request(path + "/" + suffix, dict(data, state_version=state["state_version"]))
        assert result["run_id"] == state["run_id"]
        return result

    def stream(path, after=None):
        headers = {"Last-Event-ID": str(after)} if after is not None else {}
        response = browser.open(
            Request(args.api + "/api/v1" + path + "/events", headers=headers), timeout=16
        )
        assert response.headers.get_content_type() == "text/event-stream"
        return response

    retry = create("retry_once")
    # Read only initial events, then disconnect before consuming the remaining history.
    with stream(retry) as first:
        seen = [next(read_events(first))]
    waiting = wait(retry, "WAITING_FOR_APPROVAL")
    assert waiting["checkpoint_id"]
    with stream(retry, seen[-1][0]) as second:
        tail = read_events(second)
        for item in tail:
            seen.append(item)
            if item[1].get("status") == "WAITING_FOR_APPROVAL":
                break
        command(retry, "approval", waiting, action="approve")
        seen.extend(tail)
    done = wait(retry, "COMPLETED")
    ids = [i for i, _ in seen]
    assert ids == list(range(1, done["event_seq"] + 1))
    assert len(done["artifacts"]) == 3
    assert [a["status"] for a in done["attempts"] if a["node_key"] == "finish:0"] == [
        "TIMED_OUT",
        "SUCCEEDED",
    ]
    print(
        json.dumps(
            {
                "run_id": done["run_id"],
                "mode": "retry_once",
                "events": ids,
                "statuses": [e["status"] for _, e in seen if e["kind"] == "state"],
            }
        )
    )

    recover = create("recover")
    command(recover, "approval", wait(recover, "WAITING_FOR_APPROVAL"), action="approve")
    failed = wait(recover, "FAILED")
    assert failed["recoverable"]
    assert len([a for a in failed["attempts"] if a["status"] == "TIMED_OUT"]) == 4
    resumed = command(recover, "resume", failed)
    assert resumed["status"] == "PENDING" and resumed["resume_count"] == 1
    done = wait(recover, "COMPLETED")
    assert failed["run_id"] == done["run_id"] and len(done["artifacts"]) == 3
    print(
        json.dumps(
            {
                "run_id": done["run_id"],
                "mode": "recover",
                "checkpoint_before_resume": failed["checkpoint_id"],
                "checkpoint_after_resume": done["checkpoint_id"],
                "finish_attempts": [
                    a["status"] for a in done["attempts"] if a["node_key"] == "finish:0"
                ],
            }
        )
    )

    stop = create("slow_finish")
    waiting = wait(stop, "WAITING_FOR_APPROVAL")
    command(stop, "approval", waiting, action="approve")
    stopped = command(stop, "cancel", wait(stop, "RUNNING", "finish:0"))
    assert stopped["status"] == "CANCELLED"
    try:
        command(stop, "approval", waiting, action="approve")
    except HTTPError as error:
        assert error.code == 409
    else:
        raise AssertionError("Approval after cancellation should conflict")
    time.sleep(5)
    assert {p["node_key"] for p in request(stop)["artifacts"]} == {"prepare:0", "review:0"}
    print(json.dumps({"run_id": stopped["run_id"], "mode": "slow_finish", "status": "CANCELLED"}))


if __name__ == "__main__":
    main()
