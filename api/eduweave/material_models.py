from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Table,
    UniqueConstraint,
    Uuid,
    func,
)

from eduweave.course_models import metadata

materials = Table(
    "materials",
    metadata,
    Column("id", Uuid, primary_key=True, default=uuid4),
    Column("course_id", Uuid, ForeignKey("courses.id"), nullable=False),
    Column("filename", String(180), nullable=False),
    UniqueConstraint("course_id", "filename", name="uq_materials_course_filename"),
)

material_versions = Table(
    "material_versions",
    metadata,
    Column("id", Uuid, primary_key=True, default=uuid4),
    Column("material_id", Uuid, ForeignKey("materials.id"), nullable=False),
    Column("version", Integer, nullable=False),
    Column("object_key", String(160), nullable=False, unique=True),
    Column("sha256", String(64), nullable=False),
    Column("size_bytes", BigInteger, nullable=False),
    Column("page_count", Integer, nullable=False),
    Column("status", String(16), nullable=False),
    Column("uploaded_by", Uuid, ForeignKey("users.id"), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    UniqueConstraint("material_id", "version", name="uq_material_versions_number"),
    UniqueConstraint("material_id", "sha256", name="uq_material_versions_digest"),
    CheckConstraint("status IN ('pending', 'ready')", name="ck_material_versions_status"),
)
