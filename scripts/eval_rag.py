"""Replay the development questions using real HTTP and export page-level metrics."""

import argparse
import json
from pathlib import Path

from check_pdf_index import demo_course


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", default="http://127.0.0.1:5173")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    dataset = Path(__file__).resolve().parents[1] / "evals/dev/rag-dev.jsonl"
    questions = [json.loads(line) for line in dataset.read_text(encoding="utf-8").splitlines()]
    request, browser, course_id, versions = demo_course(args.api, "S06 RAG evaluation")
    rows = []
    for mode in ("keyword", "vector"):
        for question in questions:
            result = request(
                f"/courses/{course_id}/rag/preview",
                {
                    "mode": mode,
                    "question": question["question"],
                    "version_ids": list(versions.values()),
                },
            )
            gold = {
                (f"{s['material_id']}-{s['material_version']}.pdf", p)
                for s in question["required_sources"]
                for p in s["physical_pages"]
            }
            found = {(c["filename"], c["page"]) for c in result["candidates"]}
            rows.append(
                {
                    "id": question["id"],
                    "answerability": question["answerability"],
                    "gold_pages": sorted(gold),
                    "hit_at_5": bool(found & gold) if gold else None,
                    "all_pages_at_5": gold <= found if gold else None,
                    **result,
                }
            )
    metrics = {}
    for mode in ("keyword", "vector"):
        group = [r for r in rows if r["mode"] == mode]
        answerable = [r for r in group if r["gold_pages"]]
        cross = [r for r in group if r["answerability"] == "cross_section"]
        metrics[mode] = {
            "recall_at_5": [sum(r["hit_at_5"] for r in answerable), len(answerable)],
            "cross_section_all_pages_at_5": [sum(r["all_pages_at_5"] for r in cross), len(cross)],
            "insufficient": [r["id"] for r in group if r["status"] == "insufficient"],
        }
    source = next(source for row in rows for source in row["sources"])
    with browser.open(args.api + source["url"], timeout=15) as pdf:
        assert pdf.status == 200 and pdf.read(5) == b"%PDF-"
    args.output.write_text(
        json.dumps(
            {
                "metrics": metrics,
                "preview_checked": source["url"],
                "results": rows,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(json.dumps(metrics, indent=2))


if __name__ == "__main__":
    main()
