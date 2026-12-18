"""Add version-bound practice tasks, attempts, learning events and feedback."""

from alembic import op

revision = "0009_practice"
down_revision = "0008_course_publication"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE practice_tasks (
            id uuid PRIMARY KEY, course_id uuid NOT NULL, version_number integer NOT NULL,
            section_id varchar(64) NOT NULL, question_index integer NOT NULL,
            created_by uuid NOT NULL REFERENCES users,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            FOREIGN KEY (course_id, version_number)
                REFERENCES course_versions (course_id, number) ON DELETE CASCADE
        )
    """)
    op.create_index(
        "ix_practice_tasks_course_version", "practice_tasks", ["course_id", "version_number"]
    )
    op.execute("""
        CREATE TABLE practice_assignments (
            task_id uuid REFERENCES practice_tasks ON DELETE CASCADE,
            student_id uuid REFERENCES users,
            PRIMARY KEY (task_id, student_id)
        )
    """)
    op.execute("""
        CREATE TABLE practice_submissions (
            id uuid PRIMARY KEY, task_id uuid NOT NULL, student_id uuid NOT NULL,
            idempotency_key uuid NOT NULL, selected_index integer NOT NULL,
            correct boolean NOT NULL, submitted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            FOREIGN KEY (task_id, student_id)
                REFERENCES practice_assignments (task_id, student_id) ON DELETE CASCADE,
            CONSTRAINT uq_practice_submission_key UNIQUE (task_id, student_id, idempotency_key)
        )
    """)
    op.create_index(
        "ix_practice_latest_attempt",
        "practice_submissions",
        ["task_id", "student_id", "submitted_at", "id"],
    )
    op.execute("""
        CREATE TABLE practice_learning_events (
            id uuid PRIMARY KEY, submission_id uuid NOT NULL UNIQUE
                REFERENCES practice_submissions ON DELETE CASCADE,
            kind varchar(32) NOT NULL
        )
    """)
    op.execute("""
        CREATE TABLE course_feedback (
            id uuid PRIMARY KEY, course_id uuid NOT NULL, version_number integer NOT NULL,
            section_id varchar(64) NOT NULL, student_id uuid NOT NULL REFERENCES users,
            message varchar(2000) NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            FOREIGN KEY (course_id, version_number)
                REFERENCES course_versions (course_id, number) ON DELETE CASCADE
        )
    """)
    op.create_index("ix_course_feedback_owner", "course_feedback", ["course_id", "student_id"])


def downgrade():
    for table in (
        "course_feedback",
        "practice_learning_events",
        "practice_submissions",
        "practice_assignments",
        "practice_tasks",
    ):
        op.drop_table(table)
