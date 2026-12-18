"""Persist immutable course quality reports and the statistics behind them."""

from alembic import op

revision = "0011_course_quality_reports"
down_revision = "0010_learning_workspace"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE course_quality_reports (
            id uuid PRIMARY KEY, course_id uuid NOT NULL, version_number integer NOT NULL,
            created_by uuid NOT NULL REFERENCES users,
            created_at timestamptz NOT NULL DEFAULT now(),
            payload jsonb NOT NULL,
            FOREIGN KEY (course_id, version_number)
                REFERENCES course_versions (course_id, number) ON DELETE CASCADE
        )
    """)
    op.create_index(
        "ix_quality_report_course_created", "course_quality_reports", ["course_id", "created_at"]
    )


def downgrade():
    op.drop_table("course_quality_reports")
