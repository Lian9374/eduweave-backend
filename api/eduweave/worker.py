from datetime import UTC, datetime, timedelta
from os import environ
from uuid import UUID

from celery import Celery
from celery.utils.log import get_task_logger
from sqlalchemy import func, select, update

from eduweave import workflow_engine, workflow_store
from eduweave.database import database_engine
from eduweave.graph import retry_projections
from eduweave.index_models import jobs
from eduweave.indexing import EMBEDDING, PARSER, build_index
from eduweave.object_store import S3ObjectStore
from eduweave.workflow_models import runs

app = Celery("eduweave", broker=environ.get("REDIS_URL", "redis://redis:6379/0"))
logger = get_task_logger(__name__)
app.conf.update(
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    task_ignore_result=True,
    worker_prefetch_multiplier=1,
    beat_schedule={
        "deliver-pending-indexes": {"task": "eduweave.dispatch", "schedule": 5.0},
        "project-approved-graphs": {"task": "eduweave.project_graphs", "schedule": 15.0},
        "deliver-workflows": {"task": "eduweave.dispatch_workflows", "schedule": 2.0},
    },
)


@app.task(name="eduweave.dispatch")
def dispatch():
    engine = database_engine()
    try:
        with engine.begin() as conn:
            ids = conn.scalars(
                select(jobs.c.id)
                .where(
                    jobs.c.status.in_(["pending", "processing"]),
                    jobs.c.parser == PARSER,
                    jobs.c.embedding == EMBEDDING,
                    jobs.c.due <= func.now(),
                )
                .order_by(jobs.c.due)
                .limit(32)
                .with_for_update(skip_locked=True)
            ).all()
            for index_id in ids:
                process.apply_async(args=[str(index_id)], retry=False)
                conn.execute(
                    update(jobs)
                    .where(jobs.c.id == index_id)
                    .values(due=datetime.now(UTC) + timedelta(seconds=60))
                )
    finally:
        engine.dispose()


@app.task(name="eduweave.index_pdf")
def process(index_id):
    engine = database_engine()
    store = S3ObjectStore.from_environment()
    try:
        state = build_index(engine, store, index_id)
        logger.info("index_id=%s status=%s", index_id, state or "skipped")
        return state
    finally:
        if store:
            store.client.close()
        engine.dispose()


@app.task(name="eduweave.project_graphs")
def project_graphs():
    engine = database_engine()
    try:
        retry_projections(engine)
    finally:
        engine.dispose()


@app.task(name="eduweave.dispatch_workflows")
def dispatch_workflows():
    engine = database_engine()
    try:
        with engine.begin() as conn:
            ids = conn.scalars(
                select(runs.c.id)
                .where(workflow_store.runnable(), runs.c.dispatch_after <= func.clock_timestamp())
                .order_by(runs.c.dispatch_after)
                .limit(16)
                .with_for_update(skip_locked=True)
            ).all()
            for run_id in ids:
                process_workflow.apply_async(args=[str(run_id)], retry=False)
                conn.execute(
                    update(runs)
                    .where(runs.c.id == run_id)
                    .values(dispatch_after=workflow_store.now(conn) + timedelta(seconds=6))
                )
    finally:
        engine.dispose()


@app.task(name="eduweave.process_workflow")
def process_workflow(run_id):
    engine = database_engine()
    try:
        workflow_engine.execute(engine, UUID(run_id))
        logger.info("workflow run_id=%s delivery finished", run_id)
    finally:
        engine.dispose()
