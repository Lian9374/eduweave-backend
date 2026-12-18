from uuid import uuid4

from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Table,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB

from eduweave.learning_models import metadata

reports = Table(
    "course_quality_reports",
    metadata,
    Column("id", Uuid, primary_key=True, default=uuid4),
    Column("course_id", Uuid, nullable=False),
    Column("version_number", Integer, nullable=False),
    Column("created_by", Uuid, ForeignKey("users.id"), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("payload", JSONB, nullable=False),
    ForeignKeyConstraint(
        ["course_id", "version_number"],
        ["course_versions.course_id", "course_versions.number"],
        ondelete="CASCADE",
    ),
    Index("ix_quality_report_course_created", "course_id", "created_at"),
)
