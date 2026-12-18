"""Create a reviewed demo graph and check recovery across a local Neo4j restart."""

import argparse
import json
import os
import time
from http.cookiejar import CookieJar
from urllib.error import HTTPError
from urllib.request import HTTPCookieProcessor, Request, build_opener

from check_pdf_index import demo_course


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", default="http://127.0.0.1:55178")
    parser.add_argument("phase", choices=["prepare", "outage", "recovered"])
    parser.add_argument("--course")
    parser.add_argument("--expect-unavailable", action="store_true")
    args = parser.parse_args()
    password = os.environ["EDUWEAVE_DEMO_PASSWORD"]

    if args.phase == "prepare":
        request, browser, course, versions = demo_course(args.api, "S07 graph projection check")
        path = f"/courses/{course}/graphs"
        request(path, {})
        answer = request(
            f"/courses/{course}/rag/preview",
            {
                "question": "atomic database transaction commit rollback",
                "version_ids": list(versions.values()),
            },
        )
        assert answer["sources"]
        graph = {
            "edit_version": 1,
            "chapters": [{"id": "storage", "name": "Cloud Persistence"}],
            "concepts": [
                {"id": "commit", "name": "Atomic commit", "chapter_id": "storage"},
                {"id": "tx", "name": "Local transaction", "chapter_id": "storage"},
            ],
            "edges": [{"concept_id": "commit", "prerequisite_id": "tx"}],
            "sources": [{"concept_id": "commit", "chunk_id": answer["sources"][0]["chunk_id"]}],
        }
        req = Request(
            args.api + "/api/v1" + path + "/1",
            method="PUT",
            data=json.dumps(graph).encode(),
            headers={"Content-Type": "application/json"},
        )
        with browser.open(req, timeout=15) as response:
            assert response.status == 200
        assert request(path + "/1/approve", {"edit_version": 2})["status"] == "approved"
        try:
            state = request(path + "/1/rebuild", {})["projection_status"]
        except HTTPError as error:
            if not args.expect_unavailable or error.code != 503:
                raise
            revision = request(path + "/1")
            assert revision["projection_status"] == "failed"
            with browser.open(args.api + revision["graph"]["sources"][0]["url"], timeout=15) as pdf:
                assert pdf.read(5) == b"%PDF-"
            print("course", course, "revision 1 approved, rebuild 503, source PDF 200")
        else:
            assert state == "ready" and not args.expect_unavailable
            print("course", course, "revision 1 ready")
        return

    if not args.course:
        parser.error("--course is required for outage and recovered")
    browser = build_opener(HTTPCookieProcessor(CookieJar()))
    path = f"/api/v1/courses/{args.course}/graphs/1"

    def request(relative, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = Request(args.api + relative, data=data, headers={"Content-Type": "application/json"})
        with browser.open(req, timeout=15) as response:
            return json.load(response)

    request("/api/v1/auth/login", {"email": "teacher@example.invalid", "password": password})
    if args.phase == "outage":
        assert request(path)["projection_status"] == "unavailable"
        try:
            request(path + "/rebuild", {})
        except HTTPError as error:
            assert error.code == 503
        else:
            raise AssertionError("Expected HTTP 503 while Neo4j is stopped")
        approved = request(path)
        assert approved["projection_status"] == "failed"
        with browser.open(args.api + approved["graph"]["sources"][0]["url"], timeout=15) as pdf:
            assert pdf.read(5) == b"%PDF-"
        print("outage: rebuild 503, approved snapshot and PDF 200")
    else:
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if request(path)["projection_status"] == "ready":
                print("recovered: worker rebuilt the same revision")
                return
            time.sleep(3)
        raise SystemExit("Worker did not restore projection")


if __name__ == "__main__":
    main()
