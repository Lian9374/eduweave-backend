from pgvector.sqlalchemy import Vector
from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    func,
)

from eduweave.material_models import metadata

jobs = Table(
    "material_indexes",
    metadata,
    Column("id", Uuid, primary_key=True, server_default=func.gen_random_uuid()),
    Column("version_id", ForeignKey("material_versions.id", ondelete="CASCADE"), nullable=False),
    Column("parser", String, nullable=False),
    Column("embedding", String, nullable=False),
    Column("status", String, nullable=False, server_default="pending"),
    Column("attempts", Integer, nullable=False, server_default="0"),
    Column("due", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("error", String),
    UniqueConstraint("version_id", "parser", "embedding", name="uq_material_index_config"),
)
pages = Table(
    "index_pages",
    metadata,
    Column("index_id", ForeignKey("material_indexes.id", ondelete="CASCADE"), primary_key=True),
    Column("page", Integer, primary_key=True),
    Column("status", String, nullable=False),
)
chunks = Table(
    "document_chunks",
    metadata,
    Column("index_id", Uuid, primary_key=True),
    Column("page", Integer, primary_key=True),
    Column("ordinal", Integer, primary_key=True),
    Column("content", Text, nullable=False),
    Column("sha256", String(64), nullable=False),
    Column("vector", Vector(128), nullable=False),
    ForeignKeyConstraint(
        ["index_id", "page"], ["index_pages.index_id", "index_pages.page"], ondelete="CASCADE"
    ),
)
