"""Upload the three demo PDFs through the API and report the worker's physical-page results."""

import argparse
import json
import os
import time
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener


def demo_course(api, title):
    browser = build_opener(HTTPCookieProcessor(CookieJar()))

    def request(path, body=None, content_type="application/json"):
        data = json.dumps(body).encode() if isinstance(body, dict) else body
        req = Request(api + "/api/v1" + path, data=data, headers={"Content-Type": content_type})
        with browser.open(req, timeout=15) as response:
            return json.load(response)

    request(
        "/auth/login",
        {"email": "teacher@example.invalid", "password": os.environ["EDUWEAVE_DEMO_PASSWORD"]},
    )
    course = request("/courses", {"title": title})
    print("course", course["id"], flush=True)
    directory = Path(__file__).resolve().parents[1] / "docs" / "demo-pdfs"
    versions = {}
    for number in range(1, 4):
        pdf = directory / f"EW-MAT-{number:02d}-v1.pdf"
        path = f"/courses/{course['id']}/materials?" + urlencode({"filename": pdf.name})
        version = request(path, pdf.read_bytes(), "application/pdf")
        versions[pdf.name] = version["id"]
        status_path = f"/material-versions/{version['id']}/index"
        deadline = time.monotonic() + 120
        while True:
            result = request(status_path)
            if result["status"] not in ("pending", "processing") or time.monotonic() >= deadline:
                break
            time.sleep(1)
        print(pdf.name, json.dumps(result, ensure_ascii=False), flush=True)
        if result["status"] != "ready" or len(result["pages"]) != version["page_count"]:
            raise SystemExit("Incomplete demo index")
        if any(p["status"] != "ready" or p["chunks"] < 1 for p in result["pages"]):
            raise SystemExit("Missing demo page evidence")
    return request, browser, course["id"], versions


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    demo_course(args.api, "S05 PDF indexing check")


if __name__ == "__main__":
    main()
