"""Add immutable published course snapshots and an active version pointer."""

from alembic import op

revision = "0008_course_publication"
down_revision = "0007_workflows"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE course_versions (
            course_id uuid REFERENCES courses ON DELETE CASCADE,
            number integer,
            run_id uuid NOT NULL REFERENCES workflow_runs ON DELETE CASCADE,
            draft_revision integer NOT NULL,
            published_by uuid NOT NULL REFERENCES users,
            snapshot jsonb NOT NULL,
            published_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (course_id, number),
            CONSTRAINT uq_course_versions_run UNIQUE (run_id)
        )
    """)
    op.execute("""
        CREATE TABLE course_publications (
            course_id uuid PRIMARY KEY,
            version_number integer NOT NULL,
            FOREIGN KEY (course_id, version_number)
                REFERENCES course_versions (course_id, number) ON DELETE CASCADE
        )
    """)


def downgrade():
    op.drop_table("course_publications")
    op.drop_table("course_versions")
