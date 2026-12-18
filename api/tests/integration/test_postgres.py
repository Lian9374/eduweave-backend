import os
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import text

from eduweave.main import app


def test_readiness_and_migration_revision(monkeypatch):
    database_url = os.getenv("EDUWEAVE_TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Set EDUWEAVE_TEST_DATABASE_URL to a migrated, isolated PostgreSQL database")

    config = Config(Path(__file__).resolve().parents[2] / "alembic.ini")
    expected_revision = ScriptDirectory.from_config(config).get_current_head()
    monkeypatch.setenv("DATABASE_URL", database_url)
    with TestClient(app) as client:
        ready = client.get("/health/ready")
        assert ready.status_code == 200
        assert ready.json() == {"status": "ok", "database": "ok"}

        with app.state.db.connect() as connection:
            revision = connection.execute(text("SELECT version_num FROM alembic_version"))
            assert revision.scalar_one() == expected_revision
