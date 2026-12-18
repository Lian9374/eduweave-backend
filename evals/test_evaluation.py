from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from eduweave.agent_models import ModelReply

from evals.__main__ import ROOT, frozen
from evals.benchmark import Budget
from evals.report import audit_rows, blind_scores, citation_review, structured, write_jsonl


class ScriptedAdapter:
    def __init__(self, responses):
        self.responses = iter(responses)

    def complete(self, task, messages, timeout):
        return ModelReply(next(self.responses), "test-fixture")


class EvaluationTest(TestCase):
    def test_manual_rating_requires_matching_output_id_and_keeps_pending_cases(self):
        rows = [
            {
                "kind": "rag",
                "run_id": "run-1",
                "case_id": "RAG-001",
                "repeat": 1,
                "answer": "Observed example.",
                "citations": [{"passage": "sample", "quote": "Example."}],
            }
        ]
        with TemporaryDirectory() as temporary:
            directory = Path(temporary)
            reviews = directory / "reviews.jsonl"
            record = {
                "citation_id": audit_rows(rows)[0]["citation_id"],
                "supported": True,
                "note": "Synthetic review-import test",
            }
            write_jsonl(reviews, [record])
            self.assertEqual(citation_review(rows, reviews)["score"], [1, 1])
            write_jsonl(reviews, [dict(record, citation_id="unrelated")])
            with self.assertRaises(ValueError):
                citation_review(rows, reviews)
            write_jsonl(directory / "blind-map.jsonl", [{"review_id": "one", "group": "B"}])
            self.assertEqual(blind_scores(directory, None)["B"]["pending"], 1)

    def test_frozen_dataset_and_development_digest(self):
        manifest, cases, sources = frozen(ROOT / "release/v1")
        self.assertEqual(manifest["version"], "release/v1")
        self.assertEqual(len(cases), 150)
        self.assertEqual(len(sources), 40)

    def test_first_pass_failure_and_repair_have_one_denominator(self):
        args = SimpleNamespace(max_calls=2, seconds=2, model="test-fixture")
        adapter = ScriptedAdapter(
            ["broken output", '{"status":"insufficient","answer":"","chunk_ids":[]}']
        )
        budget = Budget(args, adapter)
        result, error = budget.structured("answer", {})
        self.assertIsNone(error)
        self.assertEqual(result["status"], "insufficient")
        self.assertEqual(structured([{"calls": budget.calls}]), {"first": [0, 1], "final": [1, 1]})

    def test_shared_initial_call_does_not_deduct_twice_or_overrun_budget(self):
        args = SimpleNamespace(max_calls=1, seconds=2, model="test-fixture")
        adapter = ScriptedAdapter(['{"status":"insufficient","answer":"","chunk_ids":[]}'])
        initial = Budget(args, adapter)
        initial.structured("answer", {}, repair=False)
        paired = Budget(args, adapter, initial.calls)
        output, error = paired.structured("answer", {})
        self.assertIsNone(output)
        self.assertEqual(error, "budget")
        self.assertEqual(sum(row["invoked"] for row in paired.calls), 1)
        self.assertEqual(
            structured([{"calls": initial.calls}, {"calls": paired.calls}]),
            {
                "first": [1, 2],
                "final": [1, 2],
            },
        )
