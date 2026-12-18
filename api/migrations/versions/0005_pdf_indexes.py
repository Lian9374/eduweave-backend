"""Add versioned physical-page indexes and backfill uploaded PDFs."""

from alembic import op

revision = "0005_pdf_indexes"
down_revision = "0004_materials"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("""
        CREATE TABLE material_indexes (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            version_id uuid NOT NULL REFERENCES material_versions(id) ON DELETE CASCADE,
            parser varchar NOT NULL, embedding varchar NOT NULL,
            status varchar NOT NULL DEFAULT 'pending', attempts integer NOT NULL DEFAULT 0,
            due timestamptz NOT NULL DEFAULT now(), error varchar,
            CONSTRAINT uq_material_index_config UNIQUE(version_id, parser, embedding))
    """)
    op.execute("""
        CREATE TABLE index_pages (
            index_id uuid REFERENCES material_indexes(id) ON DELETE CASCADE,
            page integer, status varchar NOT NULL, PRIMARY KEY(index_id, page))
    """)
    op.execute("""
        CREATE TABLE document_chunks (
            index_id uuid, page integer, ordinal integer, content text NOT NULL,
            sha256 varchar(64) NOT NULL, vector vector(128) NOT NULL,
            PRIMARY KEY(index_id, page, ordinal),
            FOREIGN KEY(index_id, page) REFERENCES index_pages(index_id, page) ON DELETE CASCADE)
    """)
    op.execute("""
        INSERT INTO material_indexes(version_id, parser, embedding)
        SELECT id, 'pypdf-page-400-v1', 'fake-hash-128-v1'
        FROM material_versions WHERE status='ready'
    """)


def downgrade():
    op.drop_table("document_chunks")
    op.drop_table("index_pages")
    op.drop_table("material_indexes")
