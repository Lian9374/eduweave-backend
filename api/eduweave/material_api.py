import re
from datetime import datetime
from hashlib import sha256
from io import BytesIO
from unicodedata import normalize
from urllib.parse import quote
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from pypdf import PdfReader
from pypdf.errors import PdfReadError
from sqlalchemy import func, insert, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from eduweave.auth import same_origin_write
from eduweave.course_api import Actor
from eduweave.course_permissions import CourseNotFound, lock_managed_course, require_course_access
from eduweave.index_models import chunks, jobs, pages
from eduweave.indexing import EMBEDDING, PARSER, schedule_index
from eduweave.material_models import material_versions, materials
from eduweave.object_store import ObjectRangeUnsatisfiable, ObjectStoreUnavailable

router = APIRouter(prefix="/api/v1", tags=["materials"])
MAX_PDF_BYTES = 10 * 1024 * 1024
MAX_PDF_PAGES = 200
PDF_MEDIA_TYPE = "application/pdf"
BYTE_RANGE = re.compile(r"bytes=([0-9]{0,20})-([0-9]{0,20})")


class MaterialSummary(BaseModel):
    id: UUID
    filename: str
    latest_version: int


class MaterialVersion(BaseModel):
    id: UUID
    material_id: UUID
    version: int
    sha256: str
    size_bytes: int
    page_count: int
    uploaded_by: UUID
    created_at: datetime


class MaterialDetail(BaseModel):
    id: UUID
    course_id: UUID
    filename: str
    versions: list[MaterialVersion]


def clean_filename(filename: str) -> str:
    filename = normalize("NFC", filename.strip())
    if (
        len(filename) <= 4
        or not filename.lower().endswith(".pdf")
        or "/" in filename
        or "\\" in filename
        or not filename.isprintable()
    ):
        raise HTTPException(422, "Use a PDF filename without a directory path")
    return filename


async def read_pdf(request: Request) -> bytes:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type != PDF_MEDIA_TYPE:
        raise HTTPException(415, "Upload an application/pdf body")
    declared = request.headers.get("content-length")
    if declared and declared.isascii() and declared.isdecimal() and int(declared) > MAX_PDF_BYTES:
        raise HTTPException(413, "PDF exceeds the 10 MiB limit")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > MAX_PDF_BYTES:
            raise HTTPException(413, "PDF exceeds the 10 MiB limit")
        data.extend(chunk)
    if not data.startswith(b"%PDF-"):
        raise HTTPException(422, "Invalid PDF header")
    return bytes(data)


def inspect_pdf(data: bytes) -> int:
    try:
        reader = PdfReader(BytesIO(data), strict=True)
        if reader.is_encrypted:
            raise HTTPException(422, "Encrypted PDFs are not supported")
        page_count = len(reader.pages)
    except (PdfReadError, RecursionError, ValueError, KeyError, TypeError, IndexError) as error:
        raise HTTPException(422, "PDF could not be parsed") from error
    if not 1 <= page_count <= MAX_PDF_PAGES:
        raise HTTPException(422, "PDF must contain 1 to 200 pages")
    return page_count


def persist_upload(
    engine: Engine,
    store,
    actor_id: UUID,
    course_id: UUID,
    filename: str,
    data: bytes,
) -> tuple[MaterialVersion, bool]:
    page_count = inspect_pdf(data)
    digest = sha256(data).hexdigest()
    try:
        with engine.begin() as connection:
            lock_managed_course(connection, actor_id, course_id)
            material_id = connection.scalar(
                select(materials.c.id).where(
                    materials.c.course_id == course_id,
                    materials.c.filename == filename,
                )
            )
            if material_id is None:
                material_id = connection.scalar(
                    insert(materials)
                    .values(course_id=course_id, filename=filename)
                    .returning(materials.c.id)
                )
            version = (
                connection.execute(
                    select(material_versions).where(
                        material_versions.c.material_id == material_id,
                        material_versions.c.sha256 == digest,
                    )
                )
                .mappings()
                .one_or_none()
            )
            if version is None:
                number = connection.scalar(
                    select(func.max(material_versions.c.version)).where(
                        material_versions.c.material_id == material_id,
                    )
                )
                version_id = uuid4()
                version = (
                    connection.execute(
                        insert(material_versions)
                        .values(
                            id=version_id,
                            material_id=material_id,
                            version=(number or 0) + 1,
                            object_key=f"courses/{course_id}/versions/{version_id}.pdf",
                            sha256=digest,
                            page_count=page_count,
                            size_bytes=len(data),
                            uploaded_by=actor_id,
                            status="pending",
                        )
                        .returning(material_versions)
                    )
                    .mappings()
                    .one()
                )
            if version["status"] == "ready":
                schedule_index(connection, version["id"])
                return MaterialVersion.model_validate(version), False

        store.put(version["object_key"], data, digest)

        with engine.begin() as connection:
            lock_managed_course(connection, actor_id, course_id)
            result = connection.execute(
                update(material_versions)
                .where(
                    material_versions.c.id == version["id"],
                    material_versions.c.status == "pending",
                )
                .values(status="ready")
            )
            schedule_index(connection, version["id"])
        return MaterialVersion.model_validate(version), result.rowcount == 1
    except SQLAlchemyError as error:
        raise HTTPException(
            503, "Upload could not be completed. Retry with the same file."
        ) from error


def authorize_upload(engine: Engine, actor_id: UUID, course_id: UUID) -> None:
    with engine.connect() as connection:
        require_course_access(connection, actor_id, course_id, manage=True)


def object_store(request: Request):
    store = request.app.state.object_store
    if store is None:
        raise ObjectStoreUnavailable
    return store


@router.post(
    "/courses/{course_id}/materials",
    status_code=201,
    dependencies=[Depends(same_origin_write)],
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                PDF_MEDIA_TYPE: {"schema": {"type": "string", "format": "binary"}},
            },
        }
    },
)
async def upload_material(
    course_id: UUID,
    request: Request,
    response: Response,
    actor: Actor,
    filename: str = Query(min_length=5, max_length=180),
) -> MaterialVersion:
    engine = request.app.state.db
    await run_in_threadpool(authorize_upload, engine, actor.id, course_id)
    filename = clean_filename(filename)
    store = object_store(request)
    data = await read_pdf(request)
    version, created = await run_in_threadpool(
        persist_upload,
        engine,
        store,
        actor.id,
        course_id,
        filename,
        data,
    )
    if not created:
        response.status_code = 200
    return version


@router.get("/courses/{course_id}/materials")
def list_materials(course_id: UUID, request: Request, actor: Actor) -> list[MaterialSummary]:
    with request.app.state.db.connect() as connection:
        require_course_access(connection, actor.id, course_id, manage=True)
        rows = connection.execute(
            select(
                materials.c.id,
                materials.c.filename,
                func.max(material_versions.c.version).label("latest_version"),
            )
            .join(material_versions, material_versions.c.material_id == materials.c.id)
            .where(materials.c.course_id == course_id, material_versions.c.status == "ready")
            .group_by(materials.c.id, materials.c.filename)
            .order_by(materials.c.filename)
        )
        return [MaterialSummary.model_validate(row) for row in rows.mappings()]


@router.get("/materials/{material_id}")
def material_detail(material_id: UUID, request: Request, actor: Actor) -> MaterialDetail:
    with request.app.state.db.connect() as connection:
        item = (
            connection.execute(select(materials).where(materials.c.id == material_id))
            .mappings()
            .one_or_none()
        )
        if item is None:
            raise CourseNotFound
        require_course_access(connection, actor.id, item["course_id"], manage=True)
        rows = (
            connection.execute(
                select(material_versions)
                .where(
                    material_versions.c.material_id == material_id,
                    material_versions.c.status == "ready",
                )
                .order_by(material_versions.c.version.desc())
            )
            .mappings()
            .all()
        )
        if not rows:
            raise CourseNotFound
        return MaterialDetail(
            **item, versions=[MaterialVersion.model_validate(row) for row in rows]
        )


def authorized_version(request: Request, actor_id: UUID, version_id: UUID):
    with request.app.state.db.connect() as connection:
        row = (
            connection.execute(
                select(material_versions, materials.c.course_id, materials.c.filename)
                .join(materials, materials.c.id == material_versions.c.material_id)
                .where(material_versions.c.id == version_id, material_versions.c.status == "ready")
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise CourseNotFound
        require_course_access(connection, actor_id, row["course_id"], manage=True)
        return row


@router.get("/material-versions/{version_id}")
def version_detail(version_id: UUID, request: Request, actor: Actor) -> MaterialVersion:
    return MaterialVersion.model_validate(authorized_version(request, actor.id, version_id))


@router.get("/material-versions/{version_id}/index")
def index_status(version_id: UUID, request: Request, actor: Actor):
    version = authorized_version(request, actor.id, version_id)
    with request.app.state.db.connect() as conn:
        job = (
            conn.execute(
                select(jobs).where(
                    jobs.c.version_id == version_id,
                    jobs.c.parser == PARSER,
                    jobs.c.embedding == EMBEDDING,
                )
            )
            .mappings()
            .one_or_none()
        )
        if job is None:
            return {
                "id": None,
                "status": "unbuilt",
                "attempts": 0,
                "error": None,
                "embedding": EMBEDDING,
                "parser": PARSER,
                "pages": [],
            }
        rows = conn.execute(
            select(pages.c.page, pages.c.status, func.count(chunks.c.ordinal))
            .select_from(pages.outerjoin(chunks))
            .where(pages.c.index_id == job["id"])
            .group_by(pages.c.page, pages.c.status)
        )
        results = {page: (status, count) for page, status, count in rows}
        return {
            "id": job["id"],
            "status": job["status"],
            "attempts": job["attempts"],
            "error": job["error"],
            "embedding": job["embedding"],
            "parser": job["parser"],
            "pages": [
                {
                    "page": n,
                    "status": results.get(n, ("pending", 0))[0],
                    "chunks": results.get(n, ("pending", 0))[1],
                }
                for n in range(1, version["page_count"] + 1)
            ],
        }


@router.post(
    "/material-versions/{version_id}/index/retry", dependencies=[Depends(same_origin_write)]
)
def retry_index(version_id: UUID, request: Request, actor: Actor):
    version = authorized_version(request, actor.id, version_id)
    with request.app.state.db.begin() as conn:
        lock_managed_course(conn, actor.id, version["course_id"])
        schedule_index(conn, version_id)
        conn.execute(
            update(jobs)
            .where(
                jobs.c.version_id == version_id,
                jobs.c.parser == PARSER,
                jobs.c.embedding == EMBEDDING,
                jobs.c.status.in_(["failed", "partial"]),
            )
            .values(status="pending", attempts=0, due=func.now(), error=None)
        )
    return {"version_id": version_id}


@router.get("/material-versions/{version_id}/preview", response_class=StreamingResponse)
def preview(version_id: UUID, request: Request, actor: Actor) -> StreamingResponse:
    version = authorized_version(request, actor.id, version_id)
    return stream_pdf(request, version)


def stream_pdf(request: Request, version) -> StreamingResponse:
    byte_range = request.headers.get("range")
    if byte_range is not None:
        bounds = BYTE_RANGE.fullmatch(byte_range)
        if bounds is None or not any(bounds.groups()):
            raise HTTPException(416, headers={"Content-Range": f"bytes */{version['size_bytes']}"})
    try:
        content = object_store(request).open(version["object_key"], byte_range)
    except ObjectRangeUnsatisfiable as error:
        raise HTTPException(
            416,
            headers={"Content-Range": f"bytes */{version['size_bytes']}"},
        ) from error

    def chunks():
        try:
            while chunk := content.body.read(64 * 1024):
                yield chunk
        finally:
            content.body.close()

    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, no-store",
        "Content-Disposition": f"inline; filename*=UTF-8''{quote(version['filename'], safe='')}",
        "Content-Length": str(content.size),
        "X-Content-Type-Options": "nosniff",
        "Cross-Origin-Resource-Policy": "same-origin",
    }
    if content.content_range:
        headers["Content-Range"] = content.content_range
    return StreamingResponse(
        chunks(),
        status_code=206 if content.content_range else 200,
        media_type=PDF_MEDIA_TYPE,
        headers=headers,
    )
