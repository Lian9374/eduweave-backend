"""Add workflow control tables and the LangGraph PostgreSQL checkpoint schema."""

from alembic import context, op
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row

revision = "0007_workflows"
down_revision = "0006_course_graph"
branch_labels = None
depends_on = None


def upgrade():
    # The saver creates indexes concurrently and tracks its own schema version.
    with op.get_context().autocommit_block():
        op.execute("CREATE SCHEMA IF NOT EXISTS workflow_checkpoint")
        op.execute("SET search_path TO workflow_checkpoint")
        try:
            if context.is_offline_mode():
                for version, statement in enumerate(PostgresSaver.MIGRATIONS):
                    op.execute(statement)
                    op.execute(
                        f"INSERT INTO checkpoint_migrations (v) VALUES ({version}) "
                        "ON CONFLICT DO NOTHING"
                    )
            else:
                connection = op.get_bind().connection.driver_connection
                original = connection.row_factory
                try:
                    connection.row_factory = dict_row
                    PostgresSaver(connection).setup()
                finally:
                    connection.row_factory = original
        finally:
            op.execute("RESET search_path")

    op.execute("""
        CREATE TABLE workflow_runs (
            id uuid PRIMARY KEY, course_id uuid NOT NULL REFERENCES courses ON DELETE CASCADE,
            actor_id uuid NOT NULL REFERENCES users,
            definition varchar NOT NULL, input jsonb NOT NULL,
            status varchar NOT NULL, state_version integer NOT NULL,
            event_seq bigint NOT NULL DEFAULT 0, resume_count integer NOT NULL DEFAULT 0,
            checkpoint_id varchar, current_node varchar, error_code varchar,
            recoverable boolean NOT NULL DEFAULT false, lease_token uuid, lease_until timestamptz,
            available_at timestamptz NOT NULL DEFAULT now(),
            dispatch_after timestamptz NOT NULL DEFAULT now(),
            created_at timestamptz NOT NULL DEFAULT now(),
            deadline_at timestamptz NOT NULL, finished_at timestamptz,
            CONSTRAINT ck_workflow_run_status CHECK (
                status IN (
                    'PENDING','RUNNING','WAITING_FOR_APPROVAL','COMPLETED','FAILED','CANCELLED'
                )
            )
        )
    """)
    op.create_index("ix_workflow_dispatch", "workflow_runs", ["status", "dispatch_after"])
    op.create_index("ix_workflow_course", "workflow_runs", ["course_id", "created_at"])
    op.execute("""
        CREATE TABLE workflow_attempts (
            run_id uuid REFERENCES workflow_runs ON DELETE CASCADE, node_key varchar,
            attempt_no integer, resume_count integer NOT NULL, status varchar NOT NULL,
            error_code varchar, started_at timestamptz NOT NULL DEFAULT now(),
            finished_at timestamptz,
            PRIMARY KEY (run_id, node_key, attempt_no)
        )
    """)
    op.execute("""
        CREATE TABLE workflow_events (
            run_id uuid REFERENCES workflow_runs ON DELETE CASCADE,
            seq bigint, kind varchar NOT NULL,
            data jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (run_id, seq)
        )
    """)
    op.execute("""
        CREATE TABLE workflow_artifacts (
            run_id uuid REFERENCES workflow_runs ON DELETE CASCADE, node_key varchar,
            payload jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (run_id, node_key)
        )
    """)
    op.execute("""
        CREATE TABLE workflow_approvals (
            run_id uuid REFERENCES workflow_runs ON DELETE CASCADE, gate_key varchar,
            actor_id uuid NOT NULL REFERENCES users, action varchar NOT NULL,
            state_version integer NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (run_id, gate_key)
        )
    """)


def downgrade():
    op.drop_table("workflow_approvals")
    op.drop_table("workflow_artifacts")
    op.drop_table("workflow_events")
    op.drop_table("workflow_attempts")
    op.drop_table("workflow_runs")
    op.execute("DROP SCHEMA workflow_checkpoint CASCADE")
