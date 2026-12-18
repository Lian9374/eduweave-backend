from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlencode
from uuid import UUID

from pydantic import Field, model_validator
from sqlalchemy import select, tuple_

from eduweave import graph, rag
from eduweave.agent_contracts import ChunkId, Contract, Key, Text
from eduweave.course_permissions import CourseNotFound, require_course_access
from eduweave.index_models import chunks, jobs
from eduweave.material_models import material_versions, materials
from eduweave.publication_models import versions as publications
from eduweave.workflow_models import runs


class ToolDenied(PermissionError):
    pass


@dataclass(frozen=True)
class AgentContext:
    """Constructed by the calling service from authentication and stored resource bindings."""

    actor_id: UUID
    course_id: UUID
    material_version_ids: tuple[UUID, ...] = ()
    graph_revision: int | None = None
    index_ids: tuple[UUID, ...] | None = None
    publication_version: int | None = None


def publication_context(conn, publication, actor_id):
    index_ids = conn.scalar(
        select(runs.c.input["index_ids"]).where(runs.c.id == publication.run_id)
    )
    return AgentContext(
        actor_id=actor_id,
        course_id=publication.course_id,
        material_version_ids=tuple(
            UUID(item) for item in publication.snapshot["material_version_ids"]
        ),
        graph_revision=publication.snapshot["graph_revision"],
        index_ids=tuple(UUID(item) for item in index_ids.values()),
        publication_version=publication.number,
    )


class SearchArgs(Contract):
    query: Text = Field(max_length=1000)
    mode: Literal["keyword", "vector"] = "keyword"


class SourceArgs(Contract):
    chunk_id: ChunkId


class ConceptArgs(Contract):
    concept_id: Key | None = None
    name: Text | None = Field(default=None, max_length=160)

    @model_validator(mode="after")
    def one_selector(self):
        if (self.concept_id is None) == (self.name is None):
            raise ValueError("Provide one concept ID or name")
        return self


TOOL_SCHEMAS = {
    "search": SearchArgs,
    "source": SourceArgs,
    "concept": ConceptArgs,
}


class ToolSession:
    def __init__(self, engine, context: AgentContext, *, manage: bool, allowed: tuple[str, ...]):
        self.engine = engine
        self.context = context
        self.manage = manage
        self.allowed = allowed
        self.candidates: dict[str, dict] = {}
        self.graph_sources: dict[UUID, dict] = {}
        with self.engine.connect() as conn:
            course = require_course_access(
                conn,
                context.actor_id,
                context.course_id,
                manage=manage,
            )
            self.role = course.membership_role
            versions = context.material_version_ids
            if len(versions) > 30 or len(set(versions)) != len(versions):
                raise ToolDenied("Invalid material bindings")
            rows = dict(
                conn.execute(
                    select(material_versions.c.id, materials.c.id)
                    .join(materials)
                    .where(
                        materials.c.course_id == context.course_id,
                        material_versions.c.status == "ready",
                        material_versions.c.id.in_(versions),
                    )
                )
                .tuples()
                .all()
            )
            if set(rows) != set(versions):
                raise CourseNotFound
            if len(set(rows.values())) != len(rows):
                raise ToolDenied("Bind only one version of each material")
            bound_graph = self.graph_snapshot(conn) if context.graph_revision is not None else None
            if context.publication_version is not None:
                self.authorize_publication(conn)
            elif course.membership_role == "student":
                if bound_graph is None:
                    raise ToolDenied("Student context requires an approved graph revision")
                self.graph_sources = {
                    UUID(source["version_id"]): source for source in bound_graph.graph["sources"]
                }
                if not set(versions) <= self.graph_sources.keys():
                    raise CourseNotFound

    def authorize(self, conn):
        course = require_course_access(
            conn,
            self.context.actor_id,
            self.context.course_id,
            manage=self.manage,
        )
        if course.membership_role != self.role:
            raise ToolDenied("Course membership changed during the run")
        if self.context.publication_version is not None:
            self.authorize_publication(conn)

    def authorize_publication(self, conn):
        publication = (
            conn.execute(
                select(publications).where(
                    publications.c.course_id == self.context.course_id,
                    publications.c.number == self.context.publication_version,
                )
            )
            .mappings()
            .one_or_none()
        )
        if publication is None or publication_context(conn, publication, self.context.actor_id) != (
            self.context
        ):
            raise CourseNotFound

    def graph_snapshot(self, conn):
        return graph.snapshot(
            conn,
            self.context.course_id,
            self.context.graph_revision,
            teacher=False,
        )

    def invoke(self, name, arguments):
        if name not in self.allowed:
            raise ToolDenied("Tool is not allowed for this task")
        args = TOOL_SCHEMAS[name].model_validate(arguments)
        with self.engine.connect() as conn:
            self.authorize(conn)
            if name == "search":
                hits = rag.retrieve(
                    conn,
                    self.context.course_id,
                    self.context.material_version_ids,
                    args.query,
                    args.mode,
                    index_ids=self.context.index_ids,
                )
                self.candidates.update((hit["chunk_id"], hit) for hit in hits)
                return [
                    {
                        "chunk_id": hit["chunk_id"],
                        "text": hit["content"],
                        "keyword_matches": hit["keyword_matches"],
                    }
                    for hit in hits
                ]
            if name == "source":
                hit = self.candidates.get(args.chunk_id)
                if hit is None:
                    raise ToolDenied("Source must be among the authorized results of this run")
                return {"chunk_id": args.chunk_id, "text": hit["content"], "page": hit["page"]}
            if self.context.graph_revision is None:
                return {"status": "unbound"}
            snapshot = self.graph_snapshot(conn).graph
            by_id = {concept["id"]: concept["name"] for concept in snapshot["concepts"]}
            concept_id = args.concept_id
            if args.name is not None:
                matches = [
                    key for key, name in by_id.items() if name.casefold() == args.name.casefold()
                ]
                if len(matches) != 1:
                    raise ToolDenied("Concept name must identify one concept in the bound revision")
                concept_id = matches[0]
            if concept_id not in by_id:
                raise ToolDenied("Concept must belong to the bound revision")
            prerequisites = [
                {"id": edge["prerequisite_id"], "name": by_id[edge["prerequisite_id"]]}
                for edge in snapshot["edges"]
                if edge["concept_id"] == concept_id
            ]
            return {"name": by_id[concept_id], "prerequisites": prerequisites}

    def citations(self, ids):
        sources = []
        for chunk_id in dict.fromkeys(ids):
            citation = rag.citation(self.candidates[chunk_id])
            if self.context.publication_version is not None:
                base = (
                    f"/api/v1/courses/{self.context.course_id}/versions/"
                    f"{self.context.publication_version}/materials/{citation['version_id']}/preview"
                )
                citation["url"] = f"{base}#page={citation['page']}"
            elif source := self.graph_sources.get(citation["version_id"]):
                query = urlencode(
                    {"concept_id": source["concept_id"], "chunk_id": source["chunk_id"]}
                )
                base = (
                    f"/api/v1/courses/{self.context.course_id}/graphs/"
                    f"{self.context.graph_revision}/source"
                )
                citation["url"] = f"{base}?{query}#page={citation['page']}"
            sources.append(citation)
        return sources

    def bind_draft_sources(self, ids):
        if not ids:
            return
        keys = {}
        for chunk_id in ids:
            index, page, ordinal = chunk_id.split(":")
            keys[UUID(index), int(page), int(ordinal)] = chunk_id
        query = rag.scoped_chunks(
            self.context.course_id,
            self.context.material_version_ids,
            chunks.c.index_id,
            chunks.c.page,
            chunks.c.ordinal,
            chunks.c.content,
            jobs.c.version_id,
            material_versions.c.version,
            materials.c.filename,
            index_ids=self.context.index_ids,
        ).where(tuple_(chunks.c.index_id, chunks.c.page, chunks.c.ordinal).in_(keys))
        with self.engine.connect() as conn:
            self.authorize(conn)
            for row in conn.execute(query).mappings():
                chunk_id = keys[row.index_id, row.page, row.ordinal]
                self.candidates[chunk_id] = dict(row, chunk_id=chunk_id)
        if not set(ids) <= self.candidates.keys():
            raise ToolDenied("Draft evidence is outside the authorized bindings")
