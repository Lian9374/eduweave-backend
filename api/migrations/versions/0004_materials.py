"""Add private PDF materials and immutable version references."""

import sqlalchemy as sa
from alembic import op

revision = "0004_materials"
down_revision = "0003_courses"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "materials",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("course_id", sa.Uuid(), sa.ForeignKey("courses.id"), nullable=False),
        sa.Column("filename", sa.String(180), nullable=False),
        sa.UniqueConstraint("course_id", "filename", name="uq_materials_course_filename"),
    )
    op.create_table(
        "material_versions",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("material_id", sa.Uuid(), sa.ForeignKey("materials.id"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("object_key", sa.String(160), nullable=False, unique=True),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("page_count", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("uploaded_by", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint("material_id", "version", name="uq_material_versions_number"),
        sa.UniqueConstraint("material_id", "sha256", name="uq_material_versions_digest"),
        sa.CheckConstraint("status IN ('pending', 'ready')", name="ck_material_versions_status"),
    )


def downgrade() -> None:
    op.drop_table("material_versions")
    op.drop_table("materials")
