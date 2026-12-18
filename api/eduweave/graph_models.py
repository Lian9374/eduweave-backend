from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Table, Uuid, func
from sqlalchemy.dialects.postgresql import JSONB

from eduweave.index_models import metadata

revisions = Table(
    "course_graph_revisions",
    metadata,
    Column("course_id", Uuid, ForeignKey("courses.id", ondelete="CASCADE"), primary_key=True),
    Column("graph_revision", Integer, primary_key=True),
    Column("edit_version", Integer, nullable=False),
    Column("status", String, nullable=False),
    Column("graph", JSONB, nullable=False),
    Column("edited_by", Uuid, ForeignKey("users.id"), nullable=False),
    Column("approved_by", Uuid, ForeignKey("users.id")),
    Column("approved_at", DateTime(timezone=True)),
    Column("projection_status", String, nullable=False),
    Column("projection_due", DateTime(timezone=True), nullable=False, server_default=func.now()),
)
