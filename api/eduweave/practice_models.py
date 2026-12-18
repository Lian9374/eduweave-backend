from uuid import uuid4

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Table,
    UniqueConstraint,
    Uuid,
    func,
)

from eduweave.publication_models import metadata

tasks = Table(
    "practice_tasks",
    metadata,
    Column("id", Uuid, primary_key=True, default=uuid4),
    Column("course_id", Uuid, nullable=False),
    Column("version_number", Integer, nullable=False),
    Column("section_id", String(64), nullable=False),
    Column("question_index", Integer, nullable=False),
    Column("created_by", Uuid, ForeignKey("users.id"), nullable=False),
    Column(
        "created_at", DateTime(timezone=True), nullable=False, server_default=func.clock_timestamp()
    ),
    ForeignKeyConstraint(
        ["course_id", "version_number"],
        ["course_versions.course_id", "course_versions.number"],
        ondelete="CASCADE",
    ),
    Index("ix_practice_tasks_course_version", "course_id", "version_number"),
)

assignments = Table(
    "practice_assignments",
    metadata,
    Column("task_id", Uuid, ForeignKey("practice_tasks.id", ondelete="CASCADE"), primary_key=True),
    Column("student_id", Uuid, ForeignKey("users.id"), primary_key=True),
)

submissions = Table(
    "practice_submissions",
    metadata,
    Column("id", Uuid, primary_key=True, default=uuid4),
    Column("task_id", Uuid, nullable=False),
    Column("student_id", Uuid, nullable=False),
    Column("idempotency_key", Uuid, nullable=False),
    Column("selected_index", Integer, nullable=False),
    Column("correct", Boolean, nullable=False),
    Column(
        "submitted_at",
        DateTime(timezone=True),
        nullable=False,
        server_default=func.clock_timestamp(),
    ),
    ForeignKeyConstraint(
        ["task_id", "student_id"],
        ["practice_assignments.task_id", "practice_assignments.student_id"],
        ondelete="CASCADE",
    ),
    UniqueConstraint("task_id", "student_id", "idempotency_key", name="uq_practice_submission_key"),
    Index("ix_practice_latest_attempt", "task_id", "student_id", "submitted_at", "id"),
)

learning_events = Table(
    "practice_learning_events",
    metadata,
    Column("id", Uuid, primary_key=True, default=uuid4),
    Column(
        "submission_id",
        Uuid,
        ForeignKey("practice_submissions.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    ),
    Column("kind", String(32), nullable=False),
)

feedback = Table(
    "course_feedback",
    metadata,
    Column("id", Uuid, primary_key=True, default=uuid4),
    Column("course_id", Uuid, nullable=False),
    Column("version_number", Integer, nullable=False),
    Column("section_id", String(64), nullable=False),
    Column("student_id", Uuid, ForeignKey("users.id"), nullable=False),
    Column("message", String(2000), nullable=False),
    Column(
        "created_at", DateTime(timezone=True), nullable=False, server_default=func.clock_timestamp()
    ),
    ForeignKeyConstraint(
        ["course_id", "version_number"],
        ["course_versions.course_id", "course_versions.number"],
        ondelete="CASCADE",
    ),
    Index("ix_course_feedback_owner", "course_id", "student_id"),
)
