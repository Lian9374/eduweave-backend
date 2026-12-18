"""Run WF-01 via the real Worker, then open the published PDF as a student."""

import argparse
import json
import os
import time
from http.cookiejar import CookieJar
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener

from check_pdf_index import demo_course


def student_request(browser, url, data=None):
    body = json.dumps(data).encode() if data is not None else None
    req = Request(url, data=body, headers={"Content-Type": "application/json"})
    with browser.open(req, timeout=15) as response:
        return json.load(response)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", default="http://127.0.0.1:55181")
    parser.add_argument("--mode", choices=["fixture", "fake", "live"], default="fixture")
    args = parser.parse_args()
    request, _, course, versions = demo_course(args.api, "S10 WF-01 publication check")
    prefix = f"/courses/{course}"
    student = build_opener(HTTPCookieProcessor(CookieJar()))
    email = "learner-a@example.invalid"
    request(prefix + "/members", {"email": email})
    student_request(
        student,
        args.api + "/api/v1/auth/login",
        {"email": email, "password": os.environ["EDUWEAVE_DEMO_PASSWORD"]},
    )
    endpoint = args.api + "/api/v1" + prefix + "/published"
    try:
        student_request(student, endpoint)
    except HTTPError as error:
        assert error.code == 404
    else:
        raise AssertionError("Learner could read a course before publication")

    start = request(
        prefix + "/authoring-runs",
        {
            "objective": "Explain the atomic local database transaction and rollback",
            "material_version_ids": [versions["EW-MAT-03-v1.pdf"]],
            "fixture": args.mode == "fixture",
        },
    )
    run_id = start["run_id"]
    assert start["trace_mode"] == args.mode
    path = f"{prefix}/runs/{run_id}"

    def wait(expected):
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            row = request(path)
            if row["status"] == expected:
                return row
            if row["status"] in {"FAILED", "CANCELLED"}:
                raise AssertionError(f"Run {run_id} stopped with {row['error_code']}")
            time.sleep(0.5)
        raise AssertionError(f"Run {run_id} did not reach {expected}")

    waiting = wait("WAITING_FOR_APPROVAL")
    artifacts = {row["node_key"]: row["payload"] for row in waiting["artifacts"]}
    if args.mode == "fixture":
        assert artifacts["review:1"]["result"]["issues"][0]["chunk_ids"]
        assert artifacts["review:1"]["result"]["verdict"] == "revise"
        assert artifacts["review:2"]["result"]["verdict"] == "pass"
        assert artifacts["draft:2"]["diff"]["modified_sections"] == [
            {"section_id": "section-1", "fields": ["outline"]},
        ]
    body = {
        "state_version": waiting["state_version"],
        "draft_revision": waiting["draft_revision"],
        "action": "approve",
    }
    assert request(path + "/approval", body)["run_id"] == run_id
    done = wait("COMPLETED")
    try:
        request(path + "/approval", body)
    except HTTPError as error:
        assert error.code == 409
    else:
        raise AssertionError("Repeated approval unexpectedly succeeded")

    result = student_request(student, endpoint)
    assert result["version"] == 1
    assert result["draft_revision"] == waiting["draft_revision"]
    with student.open(args.api + result["evidence"][0]["url"], timeout=15) as pdf:
        assert pdf.status == 200 and pdf.read(5) == b"%PDF-"
    print(
        json.dumps(
            {
                "run_id": run_id,
                "status": done["status"],
                "trace_mode": result["trace_mode"],
                "draft_revision": result["draft_revision"],
                "version": result["version"],
                "source": result["evidence"][0]["url"],
                "reviews": {
                    key: value["result"]["verdict"]
                    for key, value in artifacts.items()
                    if key.startswith("review:")
                },
                "model_calls": [
                    call for a in artifacts.values() for call in a.get("model_calls", [])
                ],
                "cost": None,
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
