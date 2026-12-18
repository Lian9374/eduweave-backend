from uuid import uuid4

from sqlalchemy import (
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    Table,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB

from eduweave.practice_models import metadata

conversations = Table(
    "learning_conversations",
    metadata,
    Column("id", Uuid, primary_key=True, default=uuid4),
    Column("course_id", Uuid, nullable=False),
    Column("version_number", Integer, nullable=False),
    Column("student_id", Uuid, ForeignKey("users.id"), nullable=False),
    Column("turn_count", Integer, nullable=False, server_default="0"),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    ForeignKeyConstraint(
        ["course_id", "version_number"],
        ["course_versions.course_id", "course_versions.number"],
        ondelete="CASCADE",
    ),
    UniqueConstraint(
        "id", "course_id", "version_number", "student_id", name="uq_learning_conversation_scope"
    ),
    Index("ix_learning_conversation_owner", "course_id", "student_id", "created_at"),
)

records = Table(
    "learning_records",
    metadata,
    Column("id", Uuid, primary_key=True, default=uuid4),
    Column("course_id", Uuid, nullable=False),
    Column("version_number", Integer, nullable=False),
    Column("student_id", Uuid, ForeignKey("users.id"), nullable=False),
    Column("conversation_id", Uuid),
    Column("turn_number", Integer),
    Column("submission_id", Uuid, ForeignKey("practice_submissions.id", ondelete="CASCADE")),
    Column("result", JSONB, nullable=False),
    Column(
        "created_at", DateTime(timezone=True), nullable=False, server_default=func.clock_timestamp()
    ),
    ForeignKeyConstraint(
        ["course_id", "version_number"],
        ["course_versions.course_id", "course_versions.number"],
        ondelete="CASCADE",
    ),
    ForeignKeyConstraint(
        ["conversation_id", "course_id", "version_number", "student_id"],
        [
            "learning_conversations.id",
            "learning_conversations.course_id",
            "learning_conversations.version_number",
            "learning_conversations.student_id",
        ],
        ondelete="CASCADE",
    ),
    CheckConstraint(
        "(submission_id IS NULL AND conversation_id IS NOT NULL AND turn_number IS NOT NULL) OR "
        "(submission_id IS NOT NULL AND conversation_id IS NULL AND turn_number IS NULL)",
        name="ck_learning_record_origin",
    ),
    UniqueConstraint("conversation_id", "turn_number", name="uq_learning_turn"),
    UniqueConstraint("submission_id", name="uq_learning_submission"),
    Index("ix_learning_record_owner", "course_id", "student_id", "created_at", "id"),
)
