"""Store private, version-bound conversations and learning recommendations."""

from alembic import op

revision = "0010_learning_workspace"
down_revision = "0009_practice"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE learning_conversations (
            id uuid PRIMARY KEY, course_id uuid NOT NULL, version_number integer NOT NULL,
            student_id uuid NOT NULL REFERENCES users, turn_count integer NOT NULL DEFAULT 0,
            created_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (course_id, version_number)
                REFERENCES course_versions (course_id, number) ON DELETE CASCADE,
            CONSTRAINT uq_learning_conversation_scope
                UNIQUE (id, course_id, version_number, student_id)
        )
    """)
    op.create_index(
        "ix_learning_conversation_owner",
        "learning_conversations",
        ["course_id", "student_id", "created_at"],
    )
    op.execute("""
        CREATE TABLE learning_records (
            id uuid PRIMARY KEY, course_id uuid NOT NULL, version_number integer NOT NULL,
            student_id uuid NOT NULL REFERENCES users, conversation_id uuid, turn_number integer,
            submission_id uuid REFERENCES practice_submissions ON DELETE CASCADE,
            result jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            FOREIGN KEY (course_id, version_number)
                REFERENCES course_versions (course_id, number) ON DELETE CASCADE,
            FOREIGN KEY (conversation_id, course_id, version_number, student_id)
                REFERENCES learning_conversations (id, course_id, version_number, student_id)
                ON DELETE CASCADE,
            CONSTRAINT ck_learning_record_origin CHECK (
                (submission_id IS NULL AND conversation_id IS NOT NULL AND turn_number IS NOT NULL)
                OR
                (submission_id IS NOT NULL AND conversation_id IS NULL AND turn_number IS NULL)
            ),
            CONSTRAINT uq_learning_turn UNIQUE (conversation_id, turn_number),
            CONSTRAINT uq_learning_submission UNIQUE (submission_id)
        )
    """)
    op.create_index(
        "ix_learning_record_owner",
        "learning_records",
        ["course_id", "student_id", "created_at", "id"],
    )


def downgrade():
    op.drop_table("learning_records")
    op.drop_table("learning_conversations")
