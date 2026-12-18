from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from eduweave.main import app


def test_live_and_failed_readiness():
    with TestClient(app) as client, patch.object(app.state.db, "connect") as connect:
        connect.side_effect = OperationalError(None, None, RuntimeError("offline"))

        live = client.get("/health/live")
        assert live.status_code == 200
        assert live.json() == {"status": "ok"}
        connect.assert_not_called()

        ready = client.get("/health/ready")
        assert ready.status_code == 503
        assert ready.json() == {"status": "unavailable", "database": "unavailable"}
        connect.assert_called_once()
