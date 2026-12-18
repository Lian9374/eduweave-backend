from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    Table,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB

from eduweave.workflow_models import metadata

versions = Table(
    "course_versions",
    metadata,
    Column("course_id", Uuid, ForeignKey("courses.id", ondelete="CASCADE"), primary_key=True),
    Column("number", Integer, primary_key=True),
    Column("run_id", Uuid, ForeignKey("workflow_runs.id", ondelete="CASCADE"), nullable=False),
    Column("draft_revision", Integer, nullable=False),
    Column("published_by", Uuid, ForeignKey("users.id"), nullable=False),
    Column("snapshot", JSONB, nullable=False),
    Column("published_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("run_id", name="uq_course_versions_run"),
)

published = Table(
    "course_publications",
    metadata,
    Column("course_id", Uuid, primary_key=True),
    Column("version_number", Integer, nullable=False),
    ForeignKeyConstraint(
        ["course_id", "version_number"],
        ["course_versions.course_id", "course_versions.number"],
        ondelete="CASCADE",
    ),
)
