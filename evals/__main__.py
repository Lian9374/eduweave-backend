import argparse
import json
import math
import os
import random
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from eduweave import rag
from eduweave.agent_models import ChatModel
from eduweave.database import database_engine

from evals import benchmark as bench
from evals.report import (
    assess,
    audit_rows,
    claim_rows,
    export_csv,
    read_jsonl,
    recovery_evidence,
    workflows_evidence,
    write_jsonl,
)

ROOT = Path(__file__).resolve().parent
EXPECTED = {"teaching": 30, "rag": 50, "learning": 30, "review": 20, "recovery": 20}


def save(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def frozen(directory):
    manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    file_map = {
        "cases.jsonl": directory / "cases.jsonl",
        "sources.jsonl": directory / "sources.jsonl",
        "dev/rag-dev.jsonl": ROOT / "dev/rag-dev.jsonl",
    }
    for name, path in file_map.items():
        if manifest["sha256"][name] != bench.digest(path.read_text(encoding="utf-8")):
            raise ValueError(f"Frozen snapshot mismatch: {name}")
    cases, sources = (read_jsonl(file_map[name]) for name in ("cases.jsonl", "sources.jsonl"))
    ids = {case["id"] for case in cases}
    if len(ids) != len(cases) or Counter(case["kind"] for case in cases) != EXPECTED:
        raise ValueError("Release IDs or coverage counts do not match")
    passages = {source["passage"] for source in sources}
    dev = read_jsonl(file_map["dev/rag-dev.jsonl"])
    questions = {row["question"] for row in dev}
    rag_items = [case for case in cases if case["kind"] == "rag"]
    if len(passages) != len(sources) or any(case["question"] in questions for case in rag_items):
        raise ValueError("Release questions or passages overlap")
    for case in cases:
        refs = case.get("gold", case.get("source_ids", []))
        if not set(refs) <= passages:
            raise ValueError(f"Unknown passage for {case['id']}")
        if case["kind"] == "rag":
            disposition = case["answerability"]
            expected_count = {"direct": 1, "cross_section": 2, "insufficient": 0}[disposition]
            if len(set(refs)) != expected_count:
                raise ValueError(f"Invalid gold evidence for {case['id']}")
    return manifest, cases, sources


def recovery(case, evidence):
    items = evidence.get(case["junit"], [])
    states = {item["status"] for item in items}
    status = (
        "failed"
        if "failed" in states
        else "passed"
        if states == {"passed"}
        else "skipped"
        if items
        else "unexecuted"
    )
    return {"status": status, "assertion": case["assertion"], "tests": items}


def run(args):
    if (
        args.repeats < 1
        or args.max_calls < 1
        or not math.isfinite(args.seconds)
        or args.seconds <= 0
    ):
        raise ValueError("Repeat count, call budget and time budget must be positive")
    rates = (args.input_price, args.output_price)
    if any(value is not None and (not math.isfinite(value) or value < 0) for value in rates):
        raise ValueError("Token prices must be finite and nonnegative")
    if (rates[0] is None) != (rates[1] is None):
        raise ValueError("Provide both input and output prices")
    adapter = None
    if args.mode == "real":
        url = os.environ.get("AGENT_URL")
        if not url or not (args.model or os.environ.get("AGENT_MODEL")):
            raise ValueError("Real mode requires AGENT_URL and AGENT_MODEL or --model")
        args.model = args.model or os.environ["AGENT_MODEL"]
        adapter = ChatModel(url, args.model, os.environ.get("AGENT_API_KEY", ""))
    else:
        if rag.EMBEDDING != "fake-hash-128-v1":
            raise ValueError("Unset external embedding configuration for fake mode")
        if args.model not in (None, "edu-fake-v1"):
            raise ValueError("Fake mode uses edu-fake-v1")
        args.model = "edu-fake-v1"

    manifest, cases, sources = frozen(args.dataset)
    prompts = {"version": bench.VERSION, "prompts": bench.PROMPTS}
    if args.prompts:
        prompts = json.loads(args.prompts.read_text(encoding="utf-8"))
        if not isinstance(prompts.get("version"), str) or set(prompts.get("prompts", {})) != set(
            bench.PROMPTS
        ):
            raise ValueError("A prompt set needs a version and all five prompts")
        bench.PROMPTS.update(prompts["prompts"])
    template = {"version": prompts["version"], "prompts": dict(bench.PROMPTS)}
    if args.smoke:
        smoke = {
            "TEACH-001",
            "TEACH-005",
            "RAG-001",
            "RAG-004",
            "RAG-005",
            "LEARN-001",
            "LEARN-002",
            "LEARN-003",
            "REVIEW-001",
            "REVIEW-002",
            "REC-001",
            "REC-020",
        }
        cases = [case for case in cases if case["id"] in smoke]
    order = random.Random(args.seed)
    order.shuffle(cases)
    run_id = str(uuid4())
    recovery_results = recovery_evidence(args.junit)
    workflows = workflows_evidence(args.workflows)
    directory = args.output
    directory.mkdir(parents=True, exist_ok=False)

    meta = {
        "run_id": run_id,
        "suite": manifest["version"],
        "dataset_sha256": manifest["sha256"],
        "started_at": datetime.now(UTC).isoformat(),
        "embedding": rag.EMBEDDING,
        "prompt_version": prompts["version"],
        "prompt_sha256": bench.digest(json.dumps(template, sort_keys=True)),
        "config": {
            key: getattr(args, key)
            for key in (
                "mode",
                "model",
                "retrieval",
                "repeats",
                "max_calls",
                "seconds",
                "seed",
                "input_price",
                "output_price",
                "smoke",
            )
        },
    }
    save(directory / "manifest.json", meta)
    save(directory / "prompts.json", template)
    save(directory / "workflows.json", workflows)
    rows, blind, mapping = [], [], []
    engine = database_engine()
    try:
        with engine.connect() as conn:
            transaction = conn.begin()
            try:
                course, version, index, bound = bench.fixture_index(conn, sources)
                for repeat in range(1, args.repeats + 1):
                    for case in cases:
                        kind = case["kind"]
                        evidence = [bound[key] for key in case.get("source_ids", [])]
                        match kind:
                            case "teaching":
                                outcomes = list(bench.teaching(case, evidence, args, adapter))
                            case "rag":
                                outcomes = [
                                    bench.retrieval(
                                        case, conn, course, version, index, bound, args, adapter
                                    )
                                ]
                            case "learning":
                                outcomes = [bench.score_learning(case)]
                            case "review":
                                outcomes = [bench.score_review(case, evidence, args, adapter)]
                            case "recovery":
                                if repeat > 1:
                                    continue
                                outcomes = [recovery(case, recovery_results)]
                        for item in outcomes:
                            row = dict(
                                item, run_id=run_id, case_id=case["id"], kind=kind, repeat=repeat
                            )
                            if kind == "rag":
                                row["expected"] = case["expected"]
                            rows.append(row)
                            if kind == "teaching":
                                anonymous = str(uuid4())
                                blind.append(
                                    {
                                        "review_id": anonymous,
                                        "objective": case["objective"],
                                        "scenario": case["scenario"],
                                        "rubric": case["criteria"],
                                        "evidence": evidence,
                                        "draft": row["output"],
                                    }
                                )
                                mapping.append(
                                    {
                                        "review_id": anonymous,
                                        "case_id": case["id"],
                                        "repeat": repeat,
                                        "group": row["group"],
                                    }
                                )
            finally:
                transaction.rollback()
    finally:
        engine.dispose()

    rows.append(dict(bench.score_progress(), run_id=run_id, repeat=1))
    order.shuffle(blind)
    write_jsonl(directory / "cases.jsonl", rows)
    export_csv(directory / "cases.csv", rows)
    write_jsonl(directory / "blind-review.jsonl", blind)
    write_jsonl(directory / "evidence-bindings.jsonl", bound.values())
    write_jsonl(directory / "blind-map.jsonl", mapping)
    write_jsonl(directory / "citation-review-queue.jsonl", audit_rows(rows))
    write_jsonl(directory / "claim-review-queue.jsonl", claim_rows(rows))
    assess(directory, rows, meta, workflows)
    print(
        json.dumps(
            {
                "run_id": run_id,
                "rows": len(rows),
                "mode": args.mode,
                "report": str(directory / "REPORT.md"),
            }
        )
    )


def main():
    parser = argparse.ArgumentParser(description="Run or reread a frozen EduWeave evaluation.")
    sub = parser.add_subparsers(required=True, dest="command")
    execute = sub.add_parser("run")
    execute.add_argument("--dataset", type=Path, default=ROOT / "release/v1")
    execute.add_argument("--mode", choices=("fake", "real"), default="fake")
    execute.add_argument("--model")
    execute.add_argument("--prompts", type=Path)
    execute.add_argument("--seed", type=int, default=17)
    execute.add_argument("--repeats", type=int, default=1)
    execute.add_argument("--max-calls", type=int, default=5)
    execute.add_argument("--seconds", type=float, default=45)
    execute.add_argument("--input-price", type=float)
    execute.add_argument("--output-price", type=float)
    execute.add_argument("--retrieval", choices=("keyword", "vector"), default="keyword")
    execute.add_argument("--junit", type=Path)
    execute.add_argument("--workflows", type=Path)
    execute.add_argument("--smoke", action="store_true")
    execute.add_argument("--output", type=Path, required=True)
    report = sub.add_parser("report")
    report.add_argument("--run", type=Path, required=True)
    report.add_argument("--citation-reviews", type=Path)
    report.add_argument("--claim-reviews", type=Path)
    report.add_argument("--blind-reviews", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "run":
            run(args)
        else:

            def read(name):
                return json.loads((args.run / name).read_text(encoding="utf-8"))

            assess(
                args.run,
                read_jsonl(args.run / "cases.jsonl"),
                read("manifest.json"),
                read("workflows.json"),
                args.citation_reviews,
                args.claim_reviews,
                args.blind_reviews,
            )
    except (OSError, ValueError) as error:
        parser.exit(2, f"{error}\n")


if __name__ == "__main__":
    main()
