from uuid import uuid4

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, String, Table, Uuid, func

from eduweave.identity import metadata

courses = Table(
    "courses",
    metadata,
    Column("id", Uuid, primary_key=True, default=uuid4),
    Column("title", String(120), nullable=False),
    Column("description", String(2000), nullable=False),
)

course_members = Table(
    "course_members",
    metadata,
    Column("course_id", Uuid, ForeignKey("courses.id", ondelete="CASCADE"), primary_key=True),
    Column("user_id", Uuid, ForeignKey("users.id"), primary_key=True, index=True),
    Column("role", String(16), nullable=False),
    Column("removed_at", DateTime(timezone=True)),
    CheckConstraint("role IN ('teacher', 'student')", name="ck_course_members_role"),
)

course_changes = Table(
    "course_changes",
    metadata,
    Column("id", Uuid, primary_key=True, default=uuid4),
    Column("course_id", Uuid, ForeignKey("courses.id"), nullable=False, index=True),
    Column("actor_id", Uuid, ForeignKey("users.id"), nullable=False),
    Column("action", String(24), nullable=False),
    Column("target_user_id", Uuid, ForeignKey("users.id")),
    Column("occurred_at", DateTime(timezone=True), server_default=func.now(), nullable=False),
)
