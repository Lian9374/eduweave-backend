from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB

from eduweave.graph_models import metadata

STATES = ("PENDING", "RUNNING", "WAITING_FOR_APPROVAL", "COMPLETED", "FAILED", "CANCELLED")

runs = Table(
    "workflow_runs",
    metadata,
    Column("id", Uuid, primary_key=True),
    Column("course_id", Uuid, ForeignKey("courses.id", ondelete="CASCADE"), nullable=False),
    Column("actor_id", Uuid, ForeignKey("users.id"), nullable=False),
    Column("definition", String, nullable=False),
    Column("input", JSONB, nullable=False),
    Column("status", String, nullable=False),
    Column("state_version", Integer, nullable=False),
    Column("event_seq", BigInteger, nullable=False, server_default="0"),
    Column("resume_count", Integer, nullable=False, server_default="0"),
    Column("checkpoint_id", String),
    Column("current_node", String),
    Column("error_code", String),
    Column("recoverable", Boolean, nullable=False, server_default="false"),
    Column("lease_token", Uuid),
    Column("lease_until", DateTime(timezone=True)),
    Column("available_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("dispatch_after", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("deadline_at", DateTime(timezone=True), nullable=False),
    Column("finished_at", DateTime(timezone=True)),
    CheckConstraint(f"status IN {STATES}", name="ck_workflow_run_status"),
    Index("ix_workflow_dispatch", "status", "dispatch_after"),
    Index("ix_workflow_course", "course_id", "created_at"),
)

attempts = Table(
    "workflow_attempts",
    metadata,
    Column("run_id", Uuid, ForeignKey("workflow_runs.id", ondelete="CASCADE"), primary_key=True),
    Column("node_key", String, primary_key=True),
    Column("attempt_no", Integer, primary_key=True),
    Column("resume_count", Integer, nullable=False),
    Column("status", String, nullable=False),
    Column("error_code", String),
    Column("started_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("finished_at", DateTime(timezone=True)),
)

events = Table(
    "workflow_events",
    metadata,
    Column("run_id", Uuid, ForeignKey("workflow_runs.id", ondelete="CASCADE"), primary_key=True),
    Column("seq", BigInteger, primary_key=True),
    Column("kind", String, nullable=False),
    Column("data", JSONB, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

artifacts = Table(
    "workflow_artifacts",
    metadata,
    Column("run_id", Uuid, ForeignKey("workflow_runs.id", ondelete="CASCADE"), primary_key=True),
    Column("node_key", String, primary_key=True),
    Column("payload", JSONB, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)

approvals = Table(
    "workflow_approvals",
    metadata,
    Column("run_id", Uuid, ForeignKey("workflow_runs.id", ondelete="CASCADE"), primary_key=True),
    Column("gate_key", String, primary_key=True),
    Column("actor_id", Uuid, ForeignKey("users.id"), nullable=False),
    Column("action", String, nullable=False),
    Column("state_version", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
)
