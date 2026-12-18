from datetime import timedelta
from uuid import UUID, uuid4

from sqlalchemy import and_, func, insert, or_, select, update

from eduweave.course_models import courses
from eduweave.course_permissions import (
    CourseManagementDenied,
    CourseNotFound,
    require_course_access,
)
from eduweave.graph import snapshot
from eduweave.material_models import material_versions, materials
from eduweave.workflow_models import approvals, artifacts, attempts, events, runs

DEFINITION = "demo/v1"
AUTHORING = "wf-01/v1"
GATE_KEY = "review:0"
MAX_ATTEMPTS = 4
MAX_RESUMES = 2
LEASE = timedelta(seconds=60)
RUN_BUDGET = timedelta(minutes=30)
TRANSITIONS = {
    "PENDING": {"RUNNING", "CANCELLED", "FAILED"},
    "RUNNING": {"PENDING", "WAITING_FOR_APPROVAL", "COMPLETED", "FAILED", "CANCELLED"},
    "WAITING_FOR_APPROVAL": {"PENDING", "CANCELLED", "FAILED"},
    "FAILED": {"PENDING", "CANCELLED"},
    "COMPLETED": set(),
    "CANCELLED": set(),
}


class RunNotFound(LookupError):
    pass


class RunConflict(RuntimeError):
    pass


class LeaseLost(RuntimeError):
    pass


def now(conn):
    return conn.scalar(select(func.clock_timestamp()))


def load(conn, run_id, *, course_id=None, lock=False):
    query = select(runs).where(runs.c.id == run_id)
    if course_id is not None:
        query = query.where(runs.c.course_id == course_id)
    if lock:
        query = query.with_for_update()
    row = conn.execute(query).mappings().one_or_none()
    if row is None:
        raise RunNotFound
    return row


def event(conn, run_id, kind, **data):
    seq = conn.scalar(
        update(runs)
        .where(runs.c.id == run_id)
        .values(event_seq=runs.c.event_seq + 1)
        .returning(runs.c.event_seq)
    )
    conn.execute(insert(events).values(run_id=run_id, seq=seq, kind=kind, data=data))


def transition(conn, row, state, **values):
    if state not in TRANSITIONS[row.status]:
        raise RunConflict
    changes = dict(status=state, state_version=row.state_version + 1, **values)
    if state != "RUNNING":
        changes.update(lease_token=None, lease_until=None)
    if state in {"COMPLETED", "FAILED", "CANCELLED"}:
        changes["finished_at"] = func.clock_timestamp()
    else:
        changes["finished_at"] = None
    conn.execute(update(runs).where(runs.c.id == row.id).values(**changes))
    event(
        conn,
        row.id,
        "state",
        status=state,
        state_version=changes["state_version"],
        error_code=values.get("error_code"),
    )


def validate_input(conn, course_id, data):
    versions = {UUID(version) for version in data["material_version_ids"]}
    rows = (
        conn.execute(
            select(material_versions.c.id, materials.c.id)
            .join(materials)
            .where(
                materials.c.course_id == course_id,
                material_versions.c.status == "ready",
                material_versions.c.id.in_(versions),
            )
        )
        .tuples()
        .all()
    )
    if {version for version, _ in rows} != versions:
        raise CourseNotFound
    if len({material for _, material in rows}) != len(versions):
        raise ValueError("Bind one version per material")
    if data["graph_revision"] is not None:
        snapshot(conn, course_id, data["graph_revision"], teacher=False)


def create(conn, course_id, actor_id, data, *, definition=DEFINITION):
    validate_input(conn, course_id, data)
    run_id = uuid4()
    conn.execute(
        insert(runs).values(
            id=run_id,
            course_id=course_id,
            actor_id=actor_id,
            definition=definition,
            input=data,
            status="PENDING",
            state_version=1,
            deadline_at=now(conn) + RUN_BUDGET,
        )
    )
    event(conn, run_id, "state", status="PENDING", state_version=1)
    return run_id


def runnable():
    return or_(
        and_(runs.c.status == "PENDING", runs.c.available_at <= func.clock_timestamp()),
        and_(runs.c.status == "RUNNING", runs.c.lease_until <= func.clock_timestamp()),
        and_(runs.c.status == "WAITING_FOR_APPROVAL", runs.c.deadline_at <= func.clock_timestamp()),
    )


def active_attempts(conn, run_id, state, reason):
    rows = conn.execute(
        update(attempts)
        .where(attempts.c.run_id == run_id, attempts.c.status == "RUNNING")
        .values(status=state, error_code=reason, finished_at=func.clock_timestamp())
        .returning(attempts.c.node_key, attempts.c.attempt_no)
    )
    for key, number in rows:
        event(
            conn,
            run_id,
            "attempt",
            node_key=key,
            attempt_no=number,
            status=state,
            error_code=reason,
        )


def lock_execution(conn, run_id):
    scope = load(conn, run_id)
    conn.execute(select(courses.c.id).where(courses.c.id == scope.course_id).with_for_update())
    return load(conn, run_id, lock=True)


def claim(engine, run_id):
    with engine.begin() as conn:
        row = lock_execution(conn, run_id)
        instant = now(conn)
        if row.status == "WAITING_FOR_APPROVAL" and row.deadline_at <= instant:
            transition(conn, row, "FAILED", error_code="deadline_exceeded", recoverable=False)
            return None
        if row.status == "RUNNING" and row.lease_until <= instant:
            active_attempts(conn, run_id, "LOST", "lease_expired")
        elif row.status != "PENDING" or row.available_at > instant:
            return None
        try:
            require_course_access(conn, row.actor_id, row.course_id, manage=True)
            validate_input(conn, row.course_id, row.input)
        except (CourseNotFound, CourseManagementDenied, ValueError):
            transition(
                conn,
                row,
                "FAILED",
                error_code="authorization_or_binding_changed",
                recoverable=False,
            )
            return None
        if instant >= row.deadline_at:
            transition(conn, row, "FAILED", error_code="deadline_exceeded", recoverable=False)
            return None
        token = uuid4()
        lease_until = min(instant + LEASE, row.deadline_at)
        if row.status == "RUNNING":
            conn.execute(
                update(runs)
                .where(runs.c.id == run_id)
                .values(
                    lease_token=token,
                    lease_until=lease_until,
                )
            )
            event(conn, run_id, "takeover", status="RUNNING", node_key=row.current_node)
        else:
            transition(
                conn,
                row,
                "RUNNING",
                lease_token=token,
                lease_until=lease_until,
                recoverable=False,
                error_code=None,
            )
        return token


def owned(conn, run_id, token):
    row = lock_execution(conn, run_id)
    if row.status != "RUNNING" or row.lease_token != token or row.lease_until <= now(conn):
        raise LeaseLost
    return row


def begin_node(engine, run_id, token, key):
    with engine.begin() as conn:
        row = owned(conn, run_id, token)
        require_course_access(conn, row.actor_id, row.course_id, manage=True)
        previous = conn.scalar(
            select(artifacts.c.payload).where(
                artifacts.c.run_id == run_id, artifacts.c.node_key == key
            )
        )
        conn.execute(
            update(runs)
            .where(runs.c.id == run_id)
            .values(
                current_node=key,
                lease_until=min(now(conn) + LEASE, row.deadline_at),
            )
        )
        if previous is not None:
            event(conn, run_id, "artifact_reused", node_key=key)
            return None, None, previous
        scope = (attempts.c.run_id == run_id, attempts.c.node_key == key)
        already = conn.scalar(
            select(func.count())
            .select_from(attempts)
            .where(*scope, attempts.c.resume_count == row.resume_count)
        )
        if already >= MAX_ATTEMPTS:
            transition(
                conn,
                row,
                "FAILED",
                error_code="attempt_budget_exhausted",
                recoverable=row.resume_count < MAX_RESUMES,
            )
            return None, None, None
        number = (conn.scalar(select(func.max(attempts.c.attempt_no)).where(*scope)) or 0) + 1
        conn.execute(
            insert(attempts).values(
                run_id=run_id,
                node_key=key,
                attempt_no=number,
                resume_count=row.resume_count,
                status="RUNNING",
            )
        )
        event(conn, run_id, "attempt", node_key=key, attempt_no=number, status="RUNNING")
        return number, already, None


def finish_node(engine, run_id, token, key, number, already, result=None, *, retry_error=None):
    with engine.begin() as conn:
        row = owned(conn, run_id, token)
        require_course_access(conn, row.actor_id, row.course_id, manage=True)
        state = "SUCCEEDED"
        if retry_error is not None:
            state = "TIMED_OUT" if retry_error == "node_timeout" else "FAILED"
        conn.execute(
            update(attempts)
            .where(
                attempts.c.run_id == run_id,
                attempts.c.node_key == key,
                attempts.c.attempt_no == number,
            )
            .values(
                status=state,
                error_code=retry_error,
                finished_at=func.clock_timestamp(),
            )
        )
        event(
            conn,
            run_id,
            "attempt",
            node_key=key,
            attempt_no=number,
            status=state,
            error_code=retry_error,
        )
        if retry_error is None:
            conn.execute(insert(artifacts).values(run_id=run_id, node_key=key, payload=result))
        elif already + 1 < MAX_ATTEMPTS:
            due = now(conn) + timedelta(seconds=2**already)
            transition(
                conn, row, "PENDING", available_at=due, dispatch_after=due, error_code=retry_error
            )
        else:
            transition(
                conn,
                row,
                "FAILED",
                error_code="attempt_budget_exhausted",
                recoverable=row.resume_count < MAX_RESUMES,
            )


def act(conn, row, actor_id, action, expected, *, gate_key=GATE_KEY):
    if (
        row.state_version != expected
        or action == "cancel"
        and row.status
        not in {
            "PENDING",
            "RUNNING",
            "WAITING_FOR_APPROVAL",
            "FAILED",
        }
    ):
        raise RunConflict
    if action == "cancel":
        active_attempts(conn, row.id, "CANCELLED", "cancelled")
        transition(conn, row, "CANCELLED", recoverable=False, error_code=None)
        event(conn, row.id, "cancelled", actor_id=str(actor_id))
        return
    instant = now(conn)
    if instant >= row.deadline_at:
        raise RunConflict
    require_course_access(conn, row.actor_id, row.course_id, manage=True)
    validate_input(conn, row.course_id, row.input)
    if action == "resume":
        if row.status != "FAILED" or not row.recoverable or row.resume_count >= MAX_RESUMES:
            raise RunConflict
        transition(
            conn,
            row,
            "PENDING",
            resume_count=row.resume_count + 1,
            recoverable=False,
            error_code=None,
            available_at=instant,
            dispatch_after=instant,
        )
        event(conn, row.id, "resumed", actor_id=str(actor_id), resume_count=row.resume_count + 1)
        return
    if row.status != "WAITING_FOR_APPROVAL" or row.current_node != gate_key:
        raise RunConflict
    conn.execute(
        insert(approvals).values(
            run_id=row.id,
            gate_key=gate_key,
            actor_id=actor_id,
            action=action,
            state_version=row.state_version,
        )
    )
    if action == "approve":
        transition(conn, row, "PENDING", available_at=instant, dispatch_after=instant)
    else:
        transition(conn, row, "FAILED", error_code="approval_rejected", recoverable=False)
    event(conn, row.id, "approval", action=action, actor_id=str(actor_id), gate_key=gate_key)
