import csv
import json
import math
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree

from evals.benchmark import digest, sums, unique_calls

WORKFLOWS = ("WF-01", "WF-02", "WF-03")


def read_jsonl(path):
    return [
        json.loads(line) for line in Path(path).read_text(encoding="utf-8-sig").splitlines() if line
    ]


def write_jsonl(path, rows):
    with path.open("w", encoding="utf-8") as stream:
        for row in rows:
            stream.write(json.dumps(row, ensure_ascii=False, default=str) + "\n")


def recovery_evidence(path):
    result = defaultdict(list)
    if path:
        tree = ElementTree.parse(path)
        for case in tree.iter("testcase"):
            name = case.attrib["name"]
            status = (
                "failed"
                if case.find("failure") is not None or case.find("error") is not None
                else "skipped"
                if case.find("skipped") is not None
                else "passed"
            )
            result[name.split("[", 1)[0]].append({"name": name, "status": status})
    return result


def workflows_evidence(path):
    if not path:
        return {"reported_repetitions": 0, "normal": []}
    report = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    expected = 0
    rows = []

    def walk(suites):
        nonlocal expected
        for suite in suites:
            for spec in suite.get("specs", []):
                if not spec["title"].startswith("S15 "):
                    continue
                for test in spec["tests"]:
                    expected += 1
                    flows = {}
                    results = test.get("results", [])
                    final = results[-1] if results else {}
                    for message in final.get("stdout", []):
                        for line in message.get("text", "").splitlines():
                            if line.startswith("S17_FLOW "):
                                item = json.loads(line.removeprefix("S17_FLOW "))
                                if item.get("trace_id"):
                                    flows[item["workflow"]] = item
                    for workflow in WORKFLOWS:
                        rows.append(
                            dict(
                                flows.get(workflow, dict(workflow=workflow)),
                                repetition=expected,
                                success=workflow in flows,
                                browser_status=final.get("status", "unexecuted"),
                                error_summary=((final.get("error") or {}).get("message") or "")[
                                    :320
                                ],
                            )
                        )
            walk(suite.get("suites", []))

    walk(report.get("suites", []))
    seen = set()
    for row in rows:
        key = row["workflow"], row.get("course")
        if row["success"] and key in seen:
            raise ValueError("Workflow evidence repeats a course")
        if row["success"]:
            seen.add(key)
    return {"reported_repetitions": expected, "normal": rows}


def structured(rows):
    stages = defaultdict(list)
    for call in unique_calls(rows).values():
        stages[call["stage_id"]].append(call)
    return {
        "first": [sum(calls[0]["valid"] for calls in stages.values()), len(stages)],
        "final": [
            sum(any(call["valid"] for call in calls) for calls in stages.values()),
            len(stages),
        ],
    }


def audit_rows(rows):
    result = []
    for row in rows:
        if row["kind"] != "rag":
            continue
        for index, citation in enumerate(row.get("citations", []), 1):
            tag = digest(
                json.dumps(
                    [row["run_id"], row["case_id"], row["repeat"], index, row["answer"], citation]
                )
            )
            result.append(
                {
                    "citation_id": tag,
                    "case_id": row["case_id"],
                    "repeat": row["repeat"],
                    "answer": row["answer"],
                    **citation,
                }
            )
    return result


def claim_rows(rows):
    return [
        {
            "answer_id": digest(
                json.dumps([row["run_id"], row["case_id"], row["repeat"], row["answer"]])
            ),
            "case_id": row["case_id"],
            "repeat": row["repeat"],
            "answer": row["answer"],
            "gold_passages": row["gold"],
            "citations": row["citations"],
            "expected": row.get("expected"),
        }
        for row in rows
        if row["kind"] == "rag" and row["status"] == "answered"
    ]


def claim_review(rows, path):
    queued = {row["answer_id"] for row in claim_rows(rows)}
    counts = {}
    for item in read_jsonl(path) if path else []:
        key = item["answer_id"]
        omitted = item["omitted_claims"]
        if (
            key not in queued
            or key in counts
            or not isinstance(omitted, list)
            or not all(isinstance(text, str) and text.strip() for text in omitted)
            or not item.get("note")
        ):
            raise ValueError("Invalid, duplicate or unmatched claim review")
        counts[key] = len(omitted)
    return {
        "answers_reviewed": len(counts),
        "answers_pending": len(queued) - len(counts),
        "omitted_claims": sum(counts.values()) if counts else None,
    }


def blind_scores(directory, path):
    mapping = {row["review_id"]: row["group"] for row in read_jsonl(directory / "blind-map.jsonl")}
    groups = defaultdict(list)
    seen = set()
    for item in read_jsonl(path) if path else []:
        key, quality, edits = item["review_id"], item["quality"], item["teacher_edits"]
        if (
            key not in mapping
            or key in seen
            or type(quality) is not int
            or not 0 <= quality <= 4
            or type(edits) is not int
            or edits < 0
            or not item.get("note")
        ):
            raise ValueError("Invalid, duplicate or unmatched blind review")
        seen.add(key)
        groups[mapping[key]].append((quality, edits))
    return {
        group: {
            "reviewed": len(items),
            "pending": sum(value == group for value in mapping.values()) - len(items),
            "mean_quality_out_of_four": round(sum(item[0] for item in items) / len(items), 3)
            if items
            else None,
            "teacher_edits": sum(item[1] for item in items) if items else None,
        }
        for group in ("A", "B", "C")
        for items in (groups[group],)
    }


def citation_review(rows, path=None):
    queue = audit_rows(rows)
    ids = {row["citation_id"] for row in queue}
    reviewed = {}
    for item in read_jsonl(path) if path else []:
        key = item["citation_id"]
        if (
            key not in ids
            or key in reviewed
            or type(item["supported"]) is not bool
            or not item.get("note")
        ):
            raise ValueError("Invalid, duplicate or unmatched citation review")
        reviewed[key] = item["supported"]
    return {
        "available": len(ids),
        "score": [sum(reviewed.values()), len(reviewed)],
        "unreviewed": len(ids) - len(reviewed),
    }


def rate(pair):
    yes, total = pair
    return f"{yes}/{total} ({100 * yes / total:.1f}%)" if total else "未执行（0 样本）"


def assess(directory, rows, meta, workflows, reviews=None, claims=None, blind=None):
    configuration = SimpleNamespace(**meta["config"])
    retrieval = [row for row in rows if row["kind"] == "rag"]
    stats = {
        "structured": structured(rows),
        "physical_model_work": sums(unique_calls(rows).values(), configuration),
    }
    for kind, field in (
        ("recall_at_5", "hit"),
        ("cross_coverage", "all_gold"),
        ("insufficient", "right_abstention"),
        ("false_answer", "false_answer"),
        ("false_abstention", "false_abstention"),
    ):
        eligible = [row[field] for row in retrieval if row[field] is not None]
        stats[kind] = [sum(eligible), len(eligible)]
    stats["citation_review"] = citation_review(rows, reviews)
    stats["claim_review"] = claim_review(rows, claims)
    stats["blind_review"] = blind_scores(directory, blind)
    stats["failure_case_ids"] = {
        label: sorted({row["case_id"] for row in retrieval if row.get(field) is outcome})
        for label, field, outcome in (
            ("没有检索到金标", "hit", False),
            ("跨章节缺少必要证据", "all_gold", False),
            ("依据不足却作答", "false_answer", True),
            ("有依据却拒答", "false_abstention", True),
        )
    }
    for kind in ("learning", "review", "progress"):
        subset = [row for row in rows if row["kind"] == kind]
        stats[kind] = [sum(row["correct"] for row in subset), len(subset)]
    recovery = [row for row in rows if row["kind"] == "recovery"]
    observed = [row for row in recovery if row["status"] not in ("unexecuted", "skipped")]
    stats["recovery"] = [sum(row["status"] == "passed" for row in observed), len(observed)]
    stats["recovery_unexecuted"] = len(recovery) - len(observed)
    normal = workflows["normal"]
    stats["normal"] = [sum(row["success"] for row in normal), len(normal)]
    stats["normal_by_workflow"] = {
        workflow: [
            sum(row["success"] for row in normal if row["workflow"] == workflow),
            sum(row["workflow"] == workflow for row in normal),
        ]
        for workflow in WORKFLOWS
    }
    stats["gates"] = {
        key: {
            "threshold": threshold,
            "observed_target": (
                "待验证" if pair[1] == 0 else "达到" if pair[0] / pair[1] >= threshold else "低于"
            ),
        }
        for key, pair, threshold in (
            ("recall_at_5", stats["recall_at_5"], 0.85),
            ("citation_accuracy", stats["citation_review"]["score"], 0.90),
            ("schema_after_repair", stats["structured"]["final"], 0.99),
            ("normal", stats["normal"], 0.95),
        )
    }
    stats["groups"] = {}
    for group in ("A", "B", "C"):
        subset = [row for row in rows if row.get("group") == group]
        durations = sorted(
            sum(call["seconds"] for call in row["calls"] if call["invoked"]) for row in subset
        )
        stats["groups"][group] = {
            "n": len(subset),
            "criteria": [
                sum(row["criteria_met"] for row in subset),
                sum(row["criteria_total"] for row in subset),
            ],
            "issues_recognized_proxy": sum(
                bool(row.get("initial_issues") and (row.get("review") or {}).get("issues"))
                for row in subset
            ),
            "fixed": sum(len(row["fixed"]) for row in subset),
            "introduced": sum(len(row["introduced"]) for row in subset),
            "proxy_false_positives": sum(len(row["proxy_false_positives"]) for row in subset),
            "teacher_edit_proxy_remaining": sum(len(row["remaining_issues"]) for row in subset),
            "model_p95_seconds": round(durations[math.ceil(0.95 * len(durations)) - 1], 6)
            if durations
            else None,
            **sums(unique_calls(subset).values(), configuration),
        }
    (directory / "metrics.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    report = [
        "# S17 评测输出",
        "",
        f"运行 `{meta['run_id']}`，模式 **{meta['config']['mode']}**，数据集 **{meta['suite']}**。",
        "",
        f"模型 `{meta['config']['model']}`，提示词 `{meta['prompt_version']}`，重复 {meta['config']['repeats']} 次。",
        f"种子 {meta['config']['seed']}。每组每案最多 {meta['config']['max_calls']} 次调用、{meta['config']['seconds']} 秒。",
        f"检索 `{meta['config']['retrieval']}`，切片来自冻结教材，嵌入标识 `{meta['embedding']}`。",
        "",
        "| 指标 | 观测 |",
        "| --- | --- |",
    ]
    metrics = {
        "可回答题 Recall@5": stats["recall_at_5"],
        "跨章节完整覆盖": stats["cross_coverage"],
        "资料不足正确拒答": stats["insufficient"],
        "资料不足假回答": stats["false_answer"],
        "可回答题误拒答": stats["false_abstention"],
        "人工引用支持率": stats["citation_review"]["score"],
        "结构首次通过": stats["structured"]["first"],
        "结构有限修复后通过": stats["structured"]["final"],
        "学习路径": stats["learning"],
        "评价": stats["review"],
        "进度统计": stats["progress"],
        "正常流程": stats["normal"],
        "恢复与边界用例": stats["recovery"],
        **stats["normal_by_workflow"],
    }
    report.extend(f"| {label} | {rate(pair)} |" for label, pair in metrics.items())
    report += [
        "",
        f"未复核引用 {stats['citation_review']['unreviewed']} 条。恢复或边界用例未执行 {stats['recovery_unexecuted']} 条。",
        "",
        "| 组 | 草稿数 | 客观检查项 | 修复 | 新问题 | 规则代理误报 | 待人工改动代理 | 调用 | P95 模型秒 | 输入/输出 Token | 费用 USD |",
        "| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for group, item in stats["groups"].items():
        tokens = (
            f"{item['input_tokens']}/{item['output_tokens']}"
            if item["input_tokens"] is not None
            else "未计量"
        )
        cost = f"{item['cost_usd']:.6f}" if item["cost_usd"] is not None else "未计量"
        report.append(
            f"| {group} | {item['n']} | {rate(item['criteria'])} | {item['fixed']} | {item['introduced']} | {item['proxy_false_positives']} | {item['teacher_edit_proxy_remaining']} | {item['calls']} | {item['model_p95_seconds']} | {tokens} | {cost} |"
        )
    report += [
        "",
        "A 每案只发起一次生成调用。B 与 C 共用该初稿，表格向各组计入该次成本，物理调用按调用 ID 去重。",
        "",
        "覆盖、误报和教师待改数基于字符串与结构规则。浏览器正常流程采用固定教学夹具。",
        "",
        "Recall@5、人工引用支持率、结构修复后通过率、正常流程成功率的发布门槛依次为 85%、90%、99%、95%。",
        "",
    ]
    for group, item in stats["blind_review"].items():
        metrics = (
            f"均分 {item['mean_quality_out_of_four']}，教师改动 {item['teacher_edits']} 项"
            if item["reviewed"]
            else "人工评分待录入"
        )
        report.append(
            f"- {group} 组已盲审 {item['reviewed']} 份，待审 {item['pending']} 份。{metrics}。"
        )
    claim = stats["claim_review"]
    omissions = claim["omitted_claims"] if claim["omitted_claims"] is not None else "待核查"
    report.append(
        f"- 漏引已核查 {claim['answers_reviewed']} 份，待审 {claim['answers_pending']} 份。遗漏论断 {omissions}。"
    )
    report.extend(["", "## 失败样例", ""])
    for label, failures in stats["failure_case_ids"].items():
        if failures:
            report.append(f"- {label} · {', '.join(failures)}")
    (directory / "REPORT.md").write_text("\n".join(report) + "\n", encoding="utf-8")
    return stats


def export_csv(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        fields = [
            "run_id",
            "case_id",
            "kind",
            "repeat",
            "group",
            "status",
            "error",
            "correct",
            "criteria_met",
            "criteria_total",
            "hit",
            "all_gold",
            "right_abstention",
            "calls",
        ]
        writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(dict(row, calls=sum(call["invoked"] for call in row.get("calls", []))))
