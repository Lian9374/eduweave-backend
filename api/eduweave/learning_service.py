import re
from datetime import timedelta
from typing import Literal
from uuid import UUID

from pydantic import Field
from sqlalchemy import func, select

from eduweave import graph, rag
from eduweave.agent_contracts import (
    Citation,
    NextLearningAction,
    PracticeFeedback,
    ProgressTask,
    TutorAnswer,
)
from eduweave.agent_models import ModelRefused, ModelTimeout, ModelUnavailable
from eduweave.agent_registry import REGISTRY, InvalidModelOutput, run_agent
from eduweave.agent_tools import ToolDenied
from eduweave.practice_service import learning_context

MODEL_FAILURES = (ModelRefused, ModelTimeout, ModelUnavailable, InvalidModelOutput, ToolDenied)


class LearningPath(NextLearningAction):
    kind: Literal["diagnostic", "review", "advance", "deferred", "explore"]
    graph_status: Literal["ready", "unbound", "unavailable"]
    event_ids: list[UUID] = Field(default_factory=list)
    concept_ids: list[str] = Field(default_factory=list)
    task_id: UUID | None = None
    sources: list[Citation] = Field(default_factory=list, max_length=5)


def management_context(conn, publication, student_id):
    observed_at = conn.scalar(select(func.clock_timestamp()))
    return learning_context(
        conn,
        publication.course_id,
        student_id,
        ProgressTask(
            course_version_number=publication.number,
            window_start=publication.published_at,
            window_end=max(observed_at, publication.published_at) + timedelta(microseconds=1),
        ),
        current=True,
    )


def invoke_model(engine, context, name, payload):
    try:
        run = run_agent(engine, context, name, payload)
    except MODEL_FAILURES:
        return None, {
            "task": name,
            "role": REGISTRY[name].role,
            "prompt_version": REGISTRY[name].prompt_version,
            "status": "unavailable",
        }
    return run, {
        **run.model_dump(mode="json", exclude={"result", "evidence"}),
        "status": "complete",
    }


def find_concept(concepts, questions):
    for question in questions:
        lower = question.casefold()
        translated = " ".join(words for label, words in rag.GLOSSARY.items() if label in lower)
        terms = set(re.findall(r"[\w]+", f"{lower} {translated}"))
        # Prefer the most specific complete concept name in the newest matching question.
        matches = [
            item
            for item in concepts.values()
            if item["name"].casefold() in lower
            or all(word in terms for word in item["name"].casefold().split())
        ]
        if matches:
            return max(matches, key=lambda item: len(item["name"]))["id"]
    return None


def path_evidence(publication, graph_sources, ids, sources):
    by_id = {item.chunk_id: item for item in sources}
    for source in publication["evidence"]:
        chunk_id = source["chunk_id"]
        if chunk_id not in by_id:
            by_id[chunk_id] = Citation.model_validate(source)
    return [
        by_id[key]
        for key in dict.fromkeys([*ids, *graph_sources, *(source.chunk_id for source in sources)])
        if key in by_id
    ][:5]


def recommend(publication, context, approved, projection, questions, sources, *, section=None):
    graph_status = (
        "unbound"
        if context.graph_revision is None
        else "unavailable"
        if projection is None
        else "ready"
    )
    concepts = {item["id"]: item for item in approved.get("concepts", [])}
    sections_by_name = {}
    for item in publication["draft"]["concepts"]:
        sections_by_name.setdefault(item["name"].casefold(), set()).add(item["section_id"])

    target = find_concept(concepts, questions)
    if target is None and section is not None:
        target = next(
            (
                key
                for key, item in concepts.items()
                if section["id"] in sections_by_name.get(item["name"].casefold(), ())
            ),
            None,
        )
    # PostgreSQL is authoritative. A projected relationship is used only when it is approved.
    projected = {(edge["concept_id"], edge["prerequisite_id"]) for edge in projection or ()}
    edges = sorted(
        (edge["concept_id"], edge["prerequisite_id"])
        for edge in approved.get("edges", [])
        if (edge["concept_id"], edge["prerequisite_id"]) in projected
    )
    prerequisites = [end for start, end in edges if start == target]
    dependent = next((start for start, end in edges if end == target), None)
    study_ids = prerequisites or ([target] if target else [])
    study_sections = {
        section_id
        for key in study_ids
        for section_id in sections_by_name.get(concepts[key]["name"].casefold(), ())
    }
    if not prerequisites and section is not None:
        study_sections.add(section["id"])
    relevant = [attempt for attempt in context.attempts if attempt.section_id in study_sections]
    wrong = [attempt for attempt in relevant if not attempt.correct]
    diagnostic = next(
        (
            task
            for task in context.pending_tasks
            if not study_sections or task.section_id in study_sections
        ),
        None,
    )
    topic = "、".join(concepts[key]["name"] for key in study_ids[:5]) or (
        section["title"] if section else "当前章节"
    )
    target_name = concepts[target]["name"] if target else "当前知识点"
    task_id = None
    if graph_status == "unavailable":
        kind, action, reason = (
            "deferred",
            "可先阅读已列出的课程资料并完成练习。",
            f"图谱修订 R{context.graph_revision} 暂不可用，依赖先修关系的建议已暂停。",
        )
        relevant = []
    elif wrong:
        kind, action, reason = (
            "review",
            f"补学 {topic}，然后重做诊断题。",
            f"你的近期作答显示 {topic} 仍需巩固。",
        )
        task_id = wrong[-1].task_id
    elif relevant:
        next_id = dependent if dependent and not prerequisites else target
        next_topic = concepts[next_id]["name"] if next_id else target_name
        if next_topic == "当前知识点" and section is not None:
            next_topic = section["title"]
        kind, action, reason = (
            "advance",
            f"尝试 {next_topic} 的进阶案例。",
            f"你对 {topic} 的相关作答均正确。",
        )
        next_sections = sections_by_name.get(next_topic.casefold(), set()) - study_sections
        task_id = next(
            (task.task_id for task in context.pending_tasks if task.section_id in next_sections),
            None,
        )
    elif study_sections or not context.attempts:
        kind, action, reason = (
            "diagnostic",
            f"先从 {topic} 的轻量诊断开始。" if diagnostic else f"先读 {topic}，再尝试本节练习。",
            "当前课程版本缺少你的相关作答记录。",
        )
        task_id = diagnostic.task_id if diagnostic else None
    else:
        kind, action, reason = (
            "explore",
            f"查看 {target_name} 的课程出处与练习。",
            "已有作答与这个问题尚无明确关联。",
        )

    graph_sources = [
        item["chunk_id"]
        for item in approved.get("sources", [])
        if item["concept_id"] in {*study_ids, target, dependent} and graph_status == "ready"
    ]
    evidence = path_evidence(
        publication, graph_sources, section["chunk_ids"] if section else (), sources
    )
    return LearningPath(
        kind=kind,
        recommendation=action,
        rationale=reason,
        graph_revision=context.graph_revision,
        graph_status=graph_status,
        event_ids=[attempt.event_id for attempt in relevant],
        concept_ids=list(dict.fromkeys(key for key in [target, *study_ids, dependent] if key))
        if graph_status == "ready"
        else [],
        task_id=task_id,
        chunk_ids=[item.chunk_id for item in evidence],
        sources=evidence,
    )


def trace(context, model, action):
    return [
        {
            "role": "Management",
            "task": "management.learning_context",
            "mode": "service",
            "course_version_number": context.course_version_number,
            "attempt_count": len(context.attempts),
            "observed_at": context.window_end.isoformat(),
        },
        model,
        {
            "role": "Learning",
            "task": "learning.next_action",
            "mode": "service",
            "policy_version": "learning.path/v1",
            "kind": action.kind,
        },
    ]


def build_turn(engine, binding, context, snapshot, approved, question, history):
    run, model_trace = invoke_model(
        engine, binding, "learning.answer", {"question": question, "history": history}
    )
    answer = (
        run.result
        if run
        else TutorAnswer(
            status="insufficient",
            answer="课程助教暂不可用。可以重试或继续查看已发布资料。",
            sources=[],
        )
    )
    action = recommend(
        snapshot,
        context,
        approved,
        prerequisites(binding),
        [question, *(item["question"] for item in reversed(history))],
        answer.sources,
    )
    return {
        "question": question,
        "answer": answer.model_dump(mode="json"),
        "path": action.model_dump(mode="json"),
        "trace": trace(context, model_trace, action),
    }


def build_feedback(engine, binding, context, snapshot, approved, attempt, section, question):
    run, model_trace = invoke_model(
        engine,
        binding,
        "evaluation.practice",
        {
            "question": question["question"],
            "selected_option": question["options"][attempt.selected_index],
            "correct_option": question["options"][question["correct_index"]],
            "correct": attempt.correct,
            "rubric": question["explanation"],
            "chunk_ids": question["chunk_ids"],
        },
    )
    feedback = (
        run.result
        if run
        else PracticeFeedback(
            explanation=question["explanation"],
            suggestion="可按课程解析复习这道题。生成式反馈暂不可用。",
            chunk_ids=question["chunk_ids"],
        )
    )
    feedback_sources = path_evidence(snapshot, (), feedback.chunk_ids or question["chunk_ids"], [])
    action = recommend(
        snapshot,
        context,
        approved,
        prerequisites(binding),
        [],
        feedback_sources,
        section=section,
    )
    return {
        "correct": attempt.correct,
        "event_id": str(attempt.event_id),
        "feedback": feedback.model_dump(mode="json"),
        "sources": [source.model_dump(mode="json") for source in feedback_sources],
        "path": action.model_dump(mode="json"),
        "trace": trace(context, model_trace, action),
    }


def prerequisites(binding):
    if binding.graph_revision is not None:
        return graph.projected_prerequisites(binding.course_id, binding.graph_revision)
    return None
