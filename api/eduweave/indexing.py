"""Version-scoped PDF indexes. Only complete indexes are query candidates."""

import hashlib
import json
import math
import re
from contextlib import closing
from io import BytesIO
from os import environ
from urllib.request import Request, urlopen

from pypdf import PdfReader
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from eduweave.index_models import chunks, jobs, pages
from eduweave.material_models import material_versions, materials

PARSER = "pypdf-page-400-v1"
MODEL = environ.get("EMBEDDING_MODEL", "")
EMBEDDING = f"model:{MODEL}:128" if MODEL else "fake-hash-128-v1"


def fake_embedding(content):
    """Deterministic lexical feature hashing for offline pipeline verification."""
    vector = [0.0] * 128
    for token in re.findall(r"[a-z0-9]+|[^\W\s]", content.casefold()):
        bucket = hashlib.sha256(token.encode()).digest()[0] % len(vector)
        vector[bucket] += 1
    if not any(vector):
        vector[0] = 1
    return vector


def embedding(content):
    if not MODEL:
        return fake_embedding(content)
    payload = json.dumps({"model": MODEL, "input": content, "dimensions": 128}).encode()
    headers = {"Content-Type": "application/json"}
    if key := environ.get("EMBEDDING_API_KEY"):
        headers["Authorization"] = f"Bearer {key}"
    request = Request(environ["EMBEDDING_URL"], data=payload, headers=headers)
    with urlopen(request, timeout=20) as response:
        vector = json.load(response)["data"][0]["embedding"]
    if len(vector) != 128 or not all(math.isfinite(v) for v in vector) or not any(vector):
        raise ValueError("Expected a finite nonzero 128-dimensional embedding")
    return vector


def schedule_index(connection, version_id):
    connection.execute(
        pg_insert(jobs)
        .values(
            version_id=version_id,
            parser=PARSER,
            embedding=EMBEDDING,
        )
        .on_conflict_do_nothing(constraint="uq_material_index_config")
    )


def index_page(connection, index_id, number, page, embed):
    content = " ".join(page.extract_text().replace("\x00", " ").split())
    state = "ready"
    if not content:
        stream = page.get_contents()
        paint = {
            b"Do",
            b"INLINE IMAGE",
            b"S",
            b"s",
            b"f",
            b"F",
            b"f*",
            b"B",
            b"B*",
            b"b",
            b"b*",
            b"sh",
        }
        drawn = stream is not None and any(op in paint for _, op in stream.operations)
        state = "no_text" if drawn else "blank"
    connection.execute(insert(pages).values(index_id=index_id, page=number, status=state))
    for ordinal, offset in enumerate(range(0, len(content), 400), 1):
        piece = content[offset : offset + 400]
        connection.execute(
            insert(chunks).values(
                index_id=index_id,
                page=number,
                ordinal=ordinal,
                content=piece,
                sha256=hashlib.sha256(piece.encode()).hexdigest(),
                vector=embed(piece),
            )
        )
    return state


def build_index(engine, store, index_id, embed=embedding):
    eligible = jobs.c.status.in_(["pending", "processing"])
    with engine.begin() as conn:
        claimed = conn.execute(
            update(jobs).where(jobs.c.id == index_id, eligible).values(status="processing")
        )
        if not claimed.rowcount:
            return
    with engine.begin() as conn:
        job = (
            conn.execute(
                select(
                    jobs,
                    material_versions.c.object_key,
                    material_versions.c.sha256,
                    material_versions.c.page_count,
                )
                .join(material_versions)
                .where(jobs.c.id == index_id, eligible)
                .with_for_update(of=jobs)
            )
            .mappings()
            .one_or_none()
        )
        if not job:
            return
        conn.execute(delete(pages).where(pages.c.index_id == index_id))
        attempt = job["attempts"] + 1
        page_number = None
        try:
            if (job["parser"], job["embedding"]) != (PARSER, EMBEDDING):
                raise ValueError("Unsupported index configuration")
            with closing(store.open(job["object_key"], None).body) as body:
                data = body.read()
            if hashlib.sha256(data).hexdigest() != job["sha256"]:
                raise ValueError("Object checksum mismatch")
            reader = PdfReader(BytesIO(data), strict=True)
            if len(reader.pages) != job["page_count"]:
                raise ValueError("Physical page count mismatch")
            status = "ready"
            for number in range(1, job["page_count"] + 1):
                page_number = number
                with conn.begin_nested():
                    state = index_page(conn, index_id, number, reader.pages[number - 1], embed)
                if state == "no_text":
                    status = "partial"
            error = None
        except Exception as exc:
            if page_number is not None:
                conn.execute(
                    insert(pages).values(index_id=index_id, page=page_number, status="failed")
                )
            status = "failed" if attempt >= 3 else "pending"
            error = type(exc).__name__
        conn.execute(
            update(jobs)
            .where(jobs.c.id == index_id)
            .values(
                status=status,
                attempts=attempt,
                error=error,
                due=func.now(),
            )
        )
        return status


def search_chunks(conn, course_id, version_id, query, limit=5):
    """Internal retrieval for an already authorized course and exact source version."""
    return (
        conn.execute(
            select(chunks.c.page, chunks.c.ordinal, chunks.c.content)
            .select_from(
                chunks.join(jobs, jobs.c.id == chunks.c.index_id)
                .join(material_versions)
                .join(materials)
            )
            .where(
                materials.c.course_id == course_id,
                jobs.c.version_id == version_id,
                jobs.c.status == "ready",
                jobs.c.parser == PARSER,
                jobs.c.embedding == EMBEDDING,
            )
            .order_by(
                chunks.c.vector.cosine_distance(embedding(query)),
                chunks.c.page,
                chunks.c.ordinal,
            )
            .limit(limit)
        )
        .mappings()
        .all()
    )
