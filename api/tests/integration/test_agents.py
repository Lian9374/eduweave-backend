import json
import os
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, insert
from test_indexing import line, pdf_with_pages
from test_materials import PDF_HEADERS, materials_sandbox  # noqa: F401

from eduweave import indexing, material_api, rag
from eduweave.agent_models import FakeModel, ModelReply, configured_model
from eduweave.agent_registry import InvalidModelOutput, run_agent
from eduweave.agent_tools import AgentContext, ToolDenied
from eduweave.course_models import course_members, courses
from eduweave.course_permissions import CourseManagementDenied, CourseNotFound

OBJECTIVE = "Explain atomic database commit and rollback"
PUBLIC_EVIDENCE = b"Atomic database commit succeeds together. A rollback restores earlier state."


class ScriptModel:
    mode = "fake"

    def __init__(self, *responses):
        self.responses = iter(responses)
        self.requests = []

    def complete(self, task, messages, timeout):
        assert timeout > 0
        self.requests.append(json.dumps(messages))
        return ModelReply(json.dumps(next(self.responses)), "test-model")


@pytest.fixture
def agent_lab(materials_sandbox, monkeypatch):  # noqa: F811
    client, engine, store, sign_in, course = materials_sandbox
    for module in (indexing, material_api, rag):
        monkeypatch.setattr(module, "PARSER", "agent-test-page-400-v1")

    def upload(content):
        response = client.post(
            f"/api/v1/courses/{course}/materials?filename=agent.pdf",
            headers=PDF_HEADERS,
            content=pdf_with_pages(line(content)),
        )
        assert response.status_code == 201
        version_id = response.json()["id"]
        index_id = client.get(f"/api/v1/material-versions/{version_id}/index").json()["id"]
        assert indexing.build_index(engine, store, index_id) == "ready"
        return UUID(version_id), f"{index_id}:1:1"

    def actor(name):
        sign_in(name)
        return UUID(client.get("/api/v1/me").json()["id"])

    teacher = actor("teacher")
    first, chunk = upload(PUBLIC_EVIDENCE)
    second, unbound_chunk = upload(b"Atomic database commit and rollback. UNBOUND EDITION.")
    return (
        client,
        engine,
        AgentContext(teacher, course, (first,)),
        second,
        chunk,
        unbound_chunk,
        actor,
    )


def test_teaching_review_learning_and_management(agent_lab):
    _, engine, context, _, chunk, _, _ = agent_lab
    model = FakeModel()
    teaching = run_agent(engine, context, "teaching.generate", {"objective": OBJECTIVE}, model)
    assert teaching.mode == "fake" and teaching.result.status == "draft"
    assert [citation.chunk_id for citation in teaching.evidence] == [chunk]
    draft = teaching.result.model_dump()
    review = run_agent(
        engine,
        context,
        "evaluation.review",
        {
            "objective": OBJECTIVE,
            "draft": draft,
        },
        model,
    )
    assert review.result.verdict == "pass"
    draft["sections"][0]["chunk_ids"] = []
    rejected = run_agent(
        engine,
        context,
        "evaluation.review",
        {
            "objective": OBJECTIVE,
            "draft": draft,
        },
        model,
    )
    assert rejected.result.verdict == "revise"
    revision = run_agent(
        engine,
        context,
        "teaching.revise",
        {
            "objective": OBJECTIVE,
            "draft": draft,
            "target_section_ids": ["section-1"],
            "review": rejected.result.model_dump(),
        },
        model,
    )
    assert revision.result.sections[0].chunk_ids == [chunk]
    learning = run_agent(engine, context, "learning.answer", {"question": OBJECTIVE}, model)
    assert learning.result.status == "answered"
    assert learning.result.sources[0].version_id == context.material_version_ids[0]
    assert "UNBOUND" not in learning.result.answer
    empty = run_agent(engine, context, "learning.answer", {"question": "nebula"}, model)
    assert empty.result.status == "insufficient" and not empty.evidence
    progress = run_agent(
        engine,
        context,
        "management.progress",
        {
            "window_start": "2026-12-01T00:00:00Z",
            "window_end": "2026-12-02T00:00:00Z",
        },
        ScriptModel(),
    )
    assert progress.mode == "service" and progress.result.facts is None
    assert progress.result.status == "pending_integration" and not progress.model_calls


def test_context_and_tools_reject_scope_injection(agent_lab):
    client, engine, context, other_version, chunk, unbound_chunk, actor = agent_lab
    task = {"question": OBJECTIVE}
    outsider = AgentContext(actor("outsider"), context.course_id, context.material_version_ids)
    with pytest.raises(CourseNotFound):
        run_agent(engine, outsider, "learning.answer", task, ScriptModel())
    foreign_course = uuid4()
    with engine.begin() as conn:
        conn.execute(
            insert(courses).values(id=foreign_course, title="Other course", description="")
        )
        conn.execute(
            insert(course_members).values(
                course_id=foreign_course,
                user_id=context.actor_id,
                role="teacher",
            )
        )
    try:
        with pytest.raises(CourseNotFound):
            run_agent(
                engine,
                AgentContext(context.actor_id, foreign_course, context.material_version_ids),
                "learning.answer",
                task,
                ScriptModel(),
            )
    finally:
        with engine.begin() as conn:
            conn.execute(delete(courses).where(courses.c.id == foreign_course))
    student = AgentContext(actor("student"), context.course_id, context.material_version_ids)
    with pytest.raises(CourseManagementDenied):
        run_agent(engine, student, "teaching.generate", {"objective": OBJECTIVE}, ScriptModel())
    with pytest.raises(ToolDenied):
        run_agent(engine, student, "learning.answer", task, ScriptModel())
    with pytest.raises(CourseNotFound):
        run_agent(
            engine,
            AgentContext(context.actor_id, context.course_id, (uuid4(),)),
            "learning.answer",
            task,
            ScriptModel(),
        )
    with pytest.raises(ToolDenied):
        mixed = AgentContext(
            context.actor_id, context.course_id, (*context.material_version_ids, other_version)
        )
        run_agent(engine, mixed, "learning.answer", task, ScriptModel())

    for name, arguments in (
        ("search", {"query": OBJECTIVE, "actor_id": str(context.actor_id)}),
        ("search", {"query": OBJECTIVE, "version_ids": [str(other_version)]}),
        ("search", {"query": OBJECTIVE, "course_id": str(uuid4())}),
        ("publish", {}),
        ("source", {"chunk_id": unbound_chunk}),
    ):
        model = ScriptModel({"tool_calls": [{"name": name, "arguments": arguments}]})
        with pytest.raises(ToolDenied):
            run_agent(engine, context, "learning.answer", task, model)
        assert str(context.actor_id) not in model.requests[0]
        assert str(context.course_id) not in model.requests[0]
        assert str(other_version) not in model.requests[0]

    actor("teacher")
    path = f"/api/v1/courses/{context.course_id}/graphs"
    client.post(path, json={})
    result = client.put(
        path + "/1",
        json={
            "edit_version": 1,
            "chapters": [],
            "concepts": [{"id": "a", "name": "Commit"}, {"id": "b", "name": "Transaction"}],
            "edges": [{"concept_id": "a", "prerequisite_id": "b"}],
            "sources": [{"concept_id": "a", "chunk_id": chunk}],
        },
    )
    assert result.status_code == 200
    assert client.post(path + "/1/approve", json={"edit_version": 2}).status_code == 200
    bound_student = AgentContext(
        actor("student"), context.course_id, context.material_version_ids, graph_revision=1
    )
    with pytest.raises(CourseNotFound):
        run_agent(
            engine,
            AgentContext(student.actor_id, context.course_id, (other_version,), 1),
            "learning.answer",
            task,
            ScriptModel(),
        )
    model = ScriptModel(
        {"tool_calls": [{"name": "concept", "arguments": {"name": "Commit"}}]},
        {"tool_calls": [{"name": "search", "arguments": {"query": OBJECTIVE}}]},
        {"tool_calls": [{"name": "source", "arguments": {"chunk_id": chunk}}]},
        {"result": {"status": "answered", "answer": "Atomic commit.", "chunk_ids": [chunk]}},
    )
    answer = run_agent(engine, bound_student, "learning.answer", task, model)
    assert "Transaction" in model.requests[1]
    assert client.get(answer.result.sources[0].url).content.startswith(b"%PDF-")
    with pytest.raises(ToolDenied):
        run_agent(
            engine,
            bound_student,
            "learning.answer",
            task,
            ScriptModel(
                {
                    "tool_calls": [
                        {"name": "concept", "arguments": {"concept_id": "a", "graph_revision": 2}}
                    ]
                },
            ),
        )


def test_result_repair_is_bounded_and_citations_are_validated(agent_lab):
    _, engine, context, _, _, unbound_chunk, _ = agent_lab
    task = {"question": OBJECTIVE}
    safe = {"result": {"status": "insufficient", "answer": "", "chunk_ids": []}}
    model = ScriptModel({"result": {"status": "invented"}}, safe)
    assert (
        run_agent(engine, context, "learning.answer", task, model).result.status == "insufficient"
    )
    assert len(model.requests) == 2
    bad = {"result": {"status": "invented"}}
    model = ScriptModel(bad, bad)
    with pytest.raises(InvalidModelOutput):
        run_agent(engine, context, "learning.answer", task, model)
    assert len(model.requests) == 2
    model = ScriptModel(
        {
            "result": {
                "status": "answered",
                "answer": "untrusted",
                "chunk_ids": [unbound_chunk],
            }
        }
    )
    result = run_agent(engine, context, "learning.answer", task, model)
    assert result.result.status == "insufficient" and result.evidence == []


def test_live_agent_structured_call(agent_lab):
    if os.getenv("EDUWEAVE_TEST_LIVE_AGENT") != "1":
        pytest.skip("Set EDUWEAVE_TEST_LIVE_AGENT=1 with a configured model and URL")
    _, engine, context, _, chunk, _, _ = agent_lab
    model = configured_model()
    assert model.mode == "live"
    run = run_agent(engine, context, "teaching.generate", {"objective": OBJECTIVE}, model)
    assert run.result.status == "draft" and {c.chunk_id for c in run.evidence} == {chunk}
    print(
        json.dumps(
            {
                "input": "test_agents.py synthetic PDF page 1: " + PUBLIC_EVIDENCE.decode(),
                "prompt_version": run.prompt_version,
                "model_calls": [call.model_dump() for call in run.model_calls],
                "cost": run.cost,
            }
        )
    )
