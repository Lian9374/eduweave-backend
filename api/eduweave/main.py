import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from os import environ

from fastapi import FastAPI, Request, Response, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import TypeAdapter
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from eduweave import (
    auth,
    authoring_api,
    course_api,
    graph_api,
    learning_api,
    material_api,
    observatory_api,
    practice_api,
    quality_api,
    rag_api,
    workflow_api,
)
from eduweave.course_permissions import CourseManagementDenied, CourseNotFound
from eduweave.database import database_engine
from eduweave.object_store import ObjectStoreUnavailable, S3ObjectStore

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.secure_session_cookie = TypeAdapter(bool).validate_python(
        environ.get("AUTH_COOKIE_SECURE", "false")
    )
    engine = database_engine()
    store = S3ObjectStore.from_environment()
    app.state.object_store = store
    app.state.db = engine
    try:
        yield
    finally:
        engine.dispose()
        if store is not None:
            store.client.close()


app = FastAPI(title="EduWeave API", lifespan=lifespan)
app.include_router(auth.router)
app.include_router(course_api.router)
app.include_router(material_api.router)
app.include_router(rag_api.router)
app.include_router(graph_api.router)
app.include_router(workflow_api.router)
app.include_router(authoring_api.router)
app.include_router(practice_api.router)
app.include_router(learning_api.router)
app.include_router(quality_api.router)
app.include_router(observatory_api.router)


@app.exception_handler(ObjectStoreUnavailable)
async def object_store_unavailable(_request: Request, _exc: ObjectStoreUnavailable) -> JSONResponse:
    return JSONResponse(
        status_code=503, content={"detail": "PDF storage unavailable. Retry later."}
    )


@app.exception_handler(CourseNotFound)
async def course_not_found(_request: Request, _exc: CourseNotFound) -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": "Course not found"})


@app.exception_handler(CourseManagementDenied)
async def course_management_denied(_request: Request, _exc: CourseManagementDenied) -> JSONResponse:
    return JSONResponse(status_code=403, content={"detail": "Course management is restricted"})


@app.exception_handler(RequestValidationError)
async def invalid_request(_request: Request, exc: RequestValidationError) -> JSONResponse:
    details = [{key: error[key] for key in ("loc", "type", "msg")} for error in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": details})


@app.get("/health/live")
def live() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/health/ready", responses={503: {"description": "Database unavailable"}})
def ready(request: Request, response: Response) -> dict[str, str]:
    try:
        with request.app.state.db.connect() as connection:
            connection.execute(text("SELECT 1")).scalar_one()
    except SQLAlchemyError:
        logger.warning("Database readiness check failed")
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return {"status": "unavailable", "database": "unavailable"}

    return {"status": "ok", "database": "ok"}
