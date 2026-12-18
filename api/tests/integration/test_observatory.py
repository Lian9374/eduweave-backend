from uuid import uuid4

from sqlalchemy import delete, insert
from test_authoring import lab  # noqa: F401
from test_materials import PASSWORD, materials_sandbox  # noqa: F401

from eduweave.identity import password_hash, users
from eduweave.workflow_store import event


def test_role_observatory_is_read_only_and_redacted(lab):  # noqa: F811
    client, engine, sign_in, _, prefix, _, start = lab
    run_id, path, _ = start()
    with engine.begin() as conn:
        event(
            conn,
            run_id,
            "fixture_redaction_probe",
            status="RUNNING",
            actor_id=str(uuid4()),
            private_note="synthetic private text",
        )
        account = uuid4()
        email = f"observatory-{account.hex}@example.com"
        digest = password_hash.hash(PASSWORD)
        conn.execute(
            insert(users).values(id=account, email=email, role="admin", password_hash=digest)
        )
    observatory = "/api/v1/observatory/runs"
    try:
        assert client.get(observatory).status_code == 403
        sign_in("student")
        assert client.get(observatory).status_code == 403
        assert client.get(prefix + "/learning/observatory").json() == []
        sign_in("outsider")
        assert client.get(prefix + "/learning/observatory").status_code == 404
        client.cookies.clear()
        assert (
            client.post(
                "/api/v1/auth/login", json={"email": email, "password": PASSWORD}
            ).status_code
            == 200
        )
        summary = next(
            row for row in client.get(observatory).json() if row["run_id"] == str(run_id)
        )
        assert summary["trace_mode"] == "fixture"
        assert "input" not in summary and "course_id" not in summary
        history = client.get(f"{observatory}/{run_id}/history").json()
        assert history["events"][-1]["kind"] == "fixture_redaction_probe"
        assert "actor_id" not in str(history) and "synthetic private text" not in str(history)
        assert client.get(path).status_code == 404
        assert client.post(path + "/cancel", json={"state_version": 1}).status_code == 404
        assert client.get(prefix + "/learning/observatory").status_code == 404
    finally:
        with engine.begin() as conn:
            conn.execute(delete(users).where(users.c.id == account))
