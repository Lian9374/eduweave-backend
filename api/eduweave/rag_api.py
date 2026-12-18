from os import environ
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from eduweave import rag
from eduweave.auth import same_origin_write
from eduweave.course_api import Actor
from eduweave.course_permissions import CourseNotFound, require_course_access
from eduweave.material_models import material_versions, materials

router = APIRouter(prefix="/api/v1", tags=["rag"])


class PreviewQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question: str = Field(min_length=1, max_length=1000)
    version_ids: list[UUID] = Field(min_length=1, max_length=30)
    mode: Literal["keyword", "vector"] = "keyword"


@router.post("/courses/{course_id}/rag/preview", dependencies=[Depends(same_origin_write)])
def preview_question(course_id: UUID, body: PreviewQuestion, request: Request, actor: Actor):
    question = body.question.strip()
    if not question:
        raise HTTPException(422, "Enter a question")
    with request.app.state.db.connect() as conn:
        require_course_access(conn, actor.id, course_id, manage=True)
        bound = dict(
            conn.execute(
                select(material_versions.c.id, materials.c.id)
                .join(materials)
                .where(
                    materials.c.course_id == course_id,
                    material_versions.c.status == "ready",
                    material_versions.c.id.in_(body.version_ids),
                )
            )
            .tuples()
            .all()
        )
        if set(bound) != set(body.version_ids):
            raise CourseNotFound
        if len(set(bound.values())) != len(bound):
            raise HTTPException(422, "Bind only one version of each material")
        try:
            candidates = rag.retrieve(conn, course_id, bound, question, body.mode)
        except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
            raise HTTPException(503, "Embedding service unavailable") from error
    draft = rag.Draft(status="insufficient", answer="", chunk_ids=[])
    if candidates:
        try:
            draft = rag.generate(question, candidates)
        except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
            raise HTTPException(503, "Answer model unavailable or returned invalid JSON") from error
    state, answer, sources = rag.resolve(draft, candidates)
    return {
        "status": state,
        "answer": answer,
        "sources": sources,
        "candidates": candidates,
        "mode": body.mode,
        "embedding": rag.EMBEDDING,
        "answer_mode": "model" if environ.get("RAG_MODEL") else "extractive_fixture",
    }
