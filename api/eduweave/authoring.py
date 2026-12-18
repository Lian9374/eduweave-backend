from copy import deepcopy
from typing import TypedDict
from uuid import UUID

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from sqlalchemy import insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from eduweave import rag
from eduweave import workflow_store as store
from eduweave.agent_contracts import ChapterPatch, CourseDraft
from eduweave.agent_models import FakeModel, ModelUnavailable, configured_model
from eduweave.agent_registry import evidence_ids, run_agent
from eduweave.agent_tools import AgentContext
from eduweave.course_models import course_changes
from eduweave.course_permissions import require_course_access
from eduweave.demo_curriculum import ArchitectureFixture
from eduweave.graph import snapshot as graph_snapshot
from eduweave.index_models import jobs
from eduweave.publication_models import published, versions
from eduweave.workflow_models import approvals, artifacts, runs

MAX_REWORK = 2


class AuthoringConflict(RuntimeError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def gate_key(revision):
    return f"author-approval:{revision}"


def gate_revision(key):
    return int(key.rsplit(":", 1)[1])


def active_version(conn, course_id):
    return conn.scalar(select(published.c.version_number).where(published.c.course_id == course_id))


def index_bindings(conn, version_ids):
    return {
        str(row.version_id): str(row.id)
        for row in conn.execute(
            select(jobs.c.version_id, jobs.c.id).where(
                jobs.c.version_id.in_([UUID(v) for v in version_ids]),
                jobs.c.status == "ready",
                jobs.c.parser == rag.PARSER,
                jobs.c.embedding == rag.EMBEDDING,
            )
        )
    }


def validate_bindings(conn, course_id, data):
    store.validate_input(conn, course_id, data)
    allowed = set(data["material_version_ids"])
    available = index_bindings(conn, allowed)
    if (
        not allowed
        or set(available) != allowed
        or "index_ids" in data
        and available != data["index_ids"]
    ):
        raise AuthoringConflict("ready_index_binding_changed")
    if data["graph_revision"] is not None:
        graph = graph_snapshot(conn, course_id, data["graph_revision"], teacher=False).graph
        if {source["version_id"] for source in graph["sources"]} - allowed:
            raise AuthoringConflict("graph_source_outside_material_bindings")
    return available


def check_run(engine, run):
    with engine.connect() as conn:
        validate_bindings(conn, run.course_id, run.input)


def read_draft(conn, run_id, revision):
    draft = conn.scalar(
        select(artifacts.c.payload).where(
            artifacts.c.run_id == run_id,
            artifacts.c.node_key == f"draft:{revision}",
        )
    )
    if draft is None:
        raise AuthoringConflict("draft_not_found")
    return draft


def report_focus(link):
    item = link["item"]
    return {
        "dimension": "objective",
        "severity": "required",
        "section_id": item["question"]["section_id"],
        "issue": item["observation"],
        "requested_change": item["requested_change"],
        "chunk_ids": [source["chunk_id"] for source in item["sources"]],
    }


def difference(previous, current):
    before = {s["id"]: s for s in previous["sections"]} if previous else {}
    after = {s["id"]: s for s in current["sections"]}
    changed = [
        {
            "section_id": key,
            "fields": [field for field in section if section[field] != before[key].get(field)],
        }
        for key, section in after.items()
        if key in before and section != before[key]
    ]
    return {
        "added_sections": sorted(after.keys() - before.keys()),
        "removed_sections": sorted(before.keys() - after.keys()),
        "modified_sections": changed,
        "concepts_changed": (previous["concepts"] if previous else []) != current["concepts"],
    }


def checked_evidence(draft, evidence, bindings):
    if draft.status != "draft":
        raise AuthoringConflict("draft_has_no_content")
    entries = [
        *draft.sections,
        *draft.concepts,
        *(item for section in draft.sections for item in section.practices),
    ]
    if any(not entry.chunk_ids for entry in entries):
        raise AuthoringConflict("missing_draft_evidence")
    by_id = {item["chunk_id"]: item for item in evidence}
    result = []
    for chunk_id in evidence_ids(draft):
        source = by_id.get(chunk_id)
        if source is None or bindings.get(source["version_id"]) != chunk_id.split(":")[0]:
            raise AuthoringConflict("draft_evidence_outside_material_bindings")
        result.append(source)
    return result


class RevisionFixture(FakeModel):
    """Deterministic two-section draft and one sourced change request."""

    def __init__(self, revision, required_rounds=1):
        self.revision = revision
        self.required_rounds = required_rounds

    def result(self, task, inputs, hits):
        result = super().result(task, inputs, hits)
        if task == "teaching.generate" and result["status"] == "draft":
            other = deepcopy(result["sections"][0])
            other.update(id="section-2", title="Independent practice")
            result["sections"].append(other)
        elif task == "evaluation.review" and self.revision <= self.required_rounds and hits:
            result = {
                "verdict": "revise",
                "issues": [
                    {
                        "dimension": "sequence",
                        "severity": "required",
                        "section_id": "section-1",
                        "issue": "Explain the rule before asking learners to apply it.",
                        "requested_change": "Add a concrete check before the example.",
                        "chunk_ids": [hits[0]["chunk_id"]],
                    }
                ],
            }
        elif task == "teaching.revise" and result["status"] == "draft":
            for section in result["sections"]:
                if section["id"] in inputs["target_section_ids"]:
                    section["outline"] = f"Revision {self.revision}: Check the rule in the source."
        return result


def model_for(run, revision):
    origin = run.input["trace_mode"]
    if origin == "fixture":
        if run.input.get("demo_curriculum"):
            return ArchitectureFixture()
        return RevisionFixture(revision)
    try:
        adapter = configured_model()
    except ModelUnavailable as error:
        raise AuthoringConflict("configured_model_changed") from error
    if adapter.mode != origin or getattr(adapter, "model", None) != run.input["model"]:
        raise AuthoringConflict("configured_model_changed")
    return adapter


class AuthorState(TypedDict, total=False):
    revision: int
    draft: dict
    review: dict
    targets: list[str]
    approved_revision: int


def build_graph(engine, run, node, saver):
    context = AgentContext(
        run.actor_id,
        run.course_id,
        tuple(UUID(v) for v in run.input["material_version_ids"]),
        run.input["graph_revision"],
        tuple(UUID(i) for i in run.input["index_ids"].values()),
    )
    objective = run.input["objective"]
    improvement = run.input.get("improvement")
    focus = report_focus(improvement) if improvement else None

    def model_call(task, payload, revision):
        check_run(engine, run)
        result = run_agent(engine, context, task, payload, model_for(run, revision))
        return result.model_dump(mode="json")

    def generate(_state):
        def calculate(_attempt):
            if improvement:
                with engine.connect() as conn:
                    base = (
                        conn.execute(
                            select(versions).filter_by(
                                course_id=run.course_id, number=run.input["base_version"]
                            )
                        )
                        .mappings()
                        .one()
                    )
                previous = base.snapshot["draft"]
                section_id = focus["section_id"]
                item = improvement["item"]
                before = next(
                    section for section in previous["sections"] if section["id"] == section_id
                )
                draft = model_call(
                    "teaching.revise",
                    {
                        "objective": objective,
                        "draft": previous,
                        "review": {"verdict": "revise", "issues": [focus]},
                        "focus": focus,
                        "target_section_ids": [section_id],
                        "case": {
                            "question": before["practices"][item["question"]["question_index"]],
                            "distractor_index": item["distractor_index"],
                        },
                    },
                    1,
                )
                current = draft["result"]
                after = next(
                    (section for section in current["sections"] if section["id"] == section_id),
                    None,
                )
                if after is None or before == after:
                    raise AuthoringConflict("quality_revision_empty")
                patch = ChapterPatch(
                    report_id=improvement["report_id"],
                    item_number=improvement["item_number"],
                    base_version=base.number,
                    base_version_id=base.run_id,
                    question_index=item["question"]["question_index"],
                    concepts=item["concepts"],
                    before=before,
                    after=after,
                    sources=item["sources"],
                )
                return dict(
                    draft,
                    revision=1,
                    previous_revision=None,
                    trace_mode=run.input["trace_mode"],
                    diff=difference(previous, current),
                    patch=patch.model_dump(mode="json"),
                )
            draft = model_call("teaching.generate", {"objective": objective}, 1)
            return dict(
                draft,
                revision=1,
                previous_revision=None,
                trace_mode=run.input["trace_mode"],
                diff=difference(None, draft["result"]),
            )

        return {"revision": 1, "draft": node("draft:1", calculate)}

    def review(state):
        revision = state["revision"]
        review_run = node(
            f"review:{revision}",
            lambda _: dict(
                model_call(
                    "evaluation.review",
                    {"objective": objective, "draft": state["draft"]["result"], "focus": focus},
                    revision,
                ),
                draft_revision=revision,
                trace_mode=run.input["trace_mode"],
            ),
        )
        targets = sorted(
            {
                issue["section_id"]
                for issue in review_run["result"]["issues"]
                if issue["severity"] == "required"
            }
        )
        return {"review": review_run, "targets": targets}

    def route(state):
        if (
            not improvement
            and state["review"]["result"]["verdict"] == "revise"
            and state["targets"]
            and state["revision"] <= MAX_REWORK
        ):
            return "revise"
        return "approval"

    def revise(state):
        revision = state["revision"] + 1
        previous = state["draft"]["result"]

        def calculate(_attempt):
            revised = model_call(
                "teaching.revise",
                {
                    "objective": objective,
                    "draft": previous,
                    "review": state["review"]["result"],
                    "target_section_ids": state["targets"],
                },
                revision,
            )
            if revised["result"]["status"] != "draft":
                raise AuthoringConflict("revision_has_no_content")
            return dict(
                revised,
                revision=revision,
                previous_revision=revision - 1,
                trace_mode=run.input["trace_mode"],
                diff=difference(previous, revised["result"]),
            )

        return {"revision": revision, "draft": node(f"draft:{revision}", calculate)}

    def approval(state):
        approved_revision = interrupt(
            {"gate_key": gate_key(state["revision"]), "draft_revision": state["revision"]}
        )
        return {"approved_revision": approved_revision}

    builder = StateGraph(AuthorState)
    builder.add_node("generate", generate)
    builder.add_node("review", review)
    builder.add_node("revise", revise)
    builder.add_node("approval", approval)
    builder.add_edge(START, "generate")
    builder.add_edge("generate", "review")
    builder.add_conditional_edges("review", route, {"revise": "revise", "approval": "approval"})
    builder.add_edge("revise", "review")
    builder.add_edge("approval", END)
    return builder.compile(checkpointer=saver)


def edit(conn, row, actor_id, expected, revision, draft):
    if (
        row.status != "WAITING_FOR_APPROVAL"
        or row.state_version != expected
        or row.current_node != gate_key(revision)
        or store.now(conn) >= row.deadline_at
    ):
        raise store.RunConflict
    if row.input.get("improvement"):
        raise AuthoringConflict("quality_revision_requires_review")
    validate_bindings(conn, row.course_id, row.input)
    previous = read_draft(conn, row.id, revision)
    evidence = checked_evidence(draft, previous["evidence"], row.input["index_ids"])
    payload = draft.model_dump(mode="json")
    number = revision + 1
    conn.execute(
        insert(artifacts).values(
            run_id=row.id,
            node_key=f"draft:{number}",
            payload={
                "revision": number,
                "previous_revision": revision,
                "result": payload,
                "evidence": evidence,
                "trace_mode": "teacher",
                "edited_by": str(actor_id),
                "diff": difference(previous["result"], payload),
            },
        )
    )
    conn.execute(
        update(runs)
        .where(runs.c.id == row.id)
        .values(current_node=gate_key(number), state_version=row.state_version + 1)
    )
    store.event(
        conn,
        row.id,
        "draft_edited",
        draft_revision=number,
        previous_revision=revision,
        actor_id=str(actor_id),
    )


def approve_guard(conn, row, revision):
    if (
        row.status != "WAITING_FOR_APPROVAL"
        or row.current_node != gate_key(revision)
        or active_version(conn, row.course_id) != row.input["base_version"]
    ):
        raise store.RunConflict
    validate_bindings(conn, row.course_id, row.input)
    require_quality_review(conn, row, revision)
    draft = read_draft(conn, row.id, revision)
    checked_evidence(
        CourseDraft.model_validate(draft["result"]), draft["evidence"], row.input["index_ids"]
    )


def require_quality_review(conn, row, revision):
    if row.input.get("improvement"):
        review = conn.scalar(
            select(artifacts.c.payload).filter_by(run_id=row.id, node_key=f"review:{revision}")
        )
        if review is None or review["result"]["verdict"] != "pass":
            raise AuthoringConflict("quality_revision_requires_review")


def publish(conn, row, revision):
    if (
        row.status != "RUNNING"
        or row.current_node != gate_key(revision)
        or active_version(conn, row.course_id) != row.input["base_version"]
    ):
        raise AuthoringConflict("publication_state_changed")
    approver = conn.scalar(
        select(approvals.c.actor_id).where(
            approvals.c.run_id == row.id,
            approvals.c.gate_key == gate_key(revision),
            approvals.c.action == "approve",
        )
    )
    if approver is None:
        raise AuthoringConflict("approval_missing")
    require_course_access(conn, approver, row.course_id, manage=True)
    validate_bindings(conn, row.course_id, row.input)
    require_quality_review(conn, row, revision)
    draft = read_draft(conn, row.id, revision)
    evidence = checked_evidence(
        CourseDraft.model_validate(draft["result"]), draft["evidence"], row.input["index_ids"]
    )
    number = (row.input["base_version"] or 0) + 1
    frozen = {
        "objective": row.input["objective"],
        "draft": draft["result"],
        "evidence": evidence,
        "material_version_ids": row.input["material_version_ids"],
        "graph_revision": row.input["graph_revision"],
        "trace_mode": row.input["trace_mode"],
    }
    if row.input.get("improvement"):
        frozen["improvement"] = draft["patch"]
    conn.execute(
        insert(versions).values(
            course_id=row.course_id,
            number=number,
            run_id=row.id,
            draft_revision=revision,
            published_by=approver,
            snapshot=frozen,
        )
    )
    conn.execute(
        pg_insert(published)
        .values(course_id=row.course_id, version_number=number)
        .on_conflict_do_update(
            index_elements=[published.c.course_id], set_={"version_number": number}
        )
    )
    conn.execute(
        insert(course_changes).values(
            course_id=row.course_id, actor_id=approver, action="published"
        )
    )
    store.event(
        conn,
        row.id,
        "published",
        draft_revision=revision,
        version_number=number,
        actor_id=str(approver),
    )
    store.transition(conn, row, "COMPLETED")
