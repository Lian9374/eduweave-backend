"""Add authoritative, versioned course graph snapshots."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0006_course_graph"
down_revision = "0005_pdf_indexes"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "course_graph_revisions",
        sa.Column(
            "course_id", sa.Uuid, sa.ForeignKey("courses.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("graph_revision", sa.Integer, primary_key=True),
        sa.Column("edit_version", sa.Integer, nullable=False),
        sa.Column("status", sa.String, nullable=False),
        sa.Column("graph", JSONB, nullable=False),
        sa.Column("edited_by", sa.Uuid, sa.ForeignKey("users.id"), nullable=False),
        sa.Column("approved_by", sa.Uuid, sa.ForeignKey("users.id")),
        sa.Column("approved_at", sa.DateTime(timezone=True)),
        sa.Column("projection_status", sa.String, nullable=False),
        sa.Column(
            "projection_due",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )


def downgrade():
    op.drop_table("course_graph_revisions")
