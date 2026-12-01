"""Reference deployment: Postgres versions, operator sessions, durable jobs.

These tests empty the database they are pointed at. They run only when
EVIDENCE_TEST_DATABASE_URL names a disposable database.
"""

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app import db, main as app_module, operators, runner, store  # noqa: E402

pytestmark = pytest.mark.skipif(
    not os.getenv("EVIDENCE_TEST_DATABASE_URL"),
    reason="EVIDENCE_TEST_DATABASE_URL not set",
)


@pytest.fixture
def pg(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", os.environ["EVIDENCE_TEST_DATABASE_URL"])
    monkeypatch.setenv("EVIDENCE_BOOTSTRAP_EMAIL", "operator@example.com")
    monkeypatch.setenv("EVIDENCE_BOOTSTRAP_PASSWORD", "correct-horse")
    monkeypatch.delenv("EVIDENCE_BOOTSTRAP_NAME", raising=False)
    saved = dict(app_module.STATE)
    db.migrate()
    db.wipe_all()
    store.reload_from_database()
    runner.reset()
    yield
    runner.reset()
    db.wipe_all()
    app_module.STATE.clear()
    app_module.STATE.update(saved)


@pytest.fixture
def client(pg):
    with TestClient(app_module.app) as test_client:
        yield test_client


def _login(client, email="operator@example.com", password="correct-horse"):
    response = client.post("/api/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    return response.json()["operator"]


def test_healthz_checks_the_database(client):
    body = client.get("/healthz").json()
    assert body["ok"] is True
    assert body["database"] is True


def test_admin_key_is_not_a_session(client):
    response = client.post(
        "/api/suspend", json={"suspended": True}, headers={"X-Admin-Key": "ci-key"}
    )
    assert response.status_code == 401


def test_login_rejects_a_wrong_password(client):
    response = client.post(
        "/api/login", json={"email": "operator@example.com", "password": "nope"}
    )
    assert response.status_code == 401


def test_no_operator_fails_closed(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", os.environ["EVIDENCE_TEST_DATABASE_URL"])
    monkeypatch.delenv("EVIDENCE_BOOTSTRAP_EMAIL", raising=False)
    monkeypatch.delenv("EVIDENCE_BOOTSTRAP_PASSWORD", raising=False)
    db.migrate()
    db.wipe_all()
    with TestClient(app_module.app) as test_client:
        response = test_client.post("/api/suspend", json={})
    assert response.status_code == 503


def test_a_runtime_record_survives_reload_and_reset_drops_it(client):
    _login(client)
    store.add(
        {
            "id": "CP-9999", "legal_name": "Runtime Co", "jurisdiction": "GB",
            "registration": "08821407", "sector": "fintech",
            "dimensions": {}, "review": {}, "trace": {}, "corrections": [],
        },
        actor="operator",
    )
    store.reload_from_database()
    assert store.get("CP-9999")["legal_name"] == "Runtime Co"
    runner.reset()
    assert store.get("CP-9999") is None
    assert len(store.all_records()) == 10


def test_attestation_appends_a_version_and_names_the_operator(client):
    _login(client)
    response = client.post("/api/attest/CP-0001/financial_stability", json={})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["by"] == "operator"
    assert body["version"] >= 2
    review = store.get("CP-0001")["review"]["financial_stability"]
    assert review["state"] == "human_reviewed"
    assert review["by"] == "operator"
    fixture = (ROOT / "data" / "counterparties" / "CP-0001.json").read_text()
    assert '"by": "s.carolan"' in fixture


def test_a_verifier_cannot_borrow_another_name(client):
    _login(client)
    response = client.post(
        "/api/admin/counterparties/CP-0001/disqualifiers",
        json={
            "class": "sanctioned_entity",
            "basis": "Match confirmed by incorporation date and address.",
            "sources": ["EV-1010"],
            "verified_by": "someone-else",
            "verified_at": "2026-11-30T12:00:00Z",
        },
    )
    assert response.status_code == 422
    assert "signed-in" in response.json()["detail"]


def test_the_signed_in_operator_can_verify(client):
    _login(client)
    response = client.post(
        "/api/admin/counterparties/CP-0001/disqualifiers",
        json={
            "class": "sanctioned_entity",
            "basis": "Match confirmed by incorporation date and address.",
            "sources": ["EV-1010"],
            "verified_by": "operator",
            "verified_at": "2026-11-30T12:00:00Z",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["verdict"] == "REJECTED"


def test_suspension_is_attributed_and_survives_reload(client):
    _login(client)
    response = client.post(
        "/api/suspend",
        json={"suspended": True, "reason": "legal review", "at": "2026-11-30T00:00:00Z"},
    )
    assert response.status_code == 200
    app_module._reload_publication()
    assert app_module.STATE["publication_suspended"] is True
    last = app_module.STATE["suspension_log"][-1]
    assert last["reason"] == "legal review"
    assert last["actor"] == "operator"
    client.post("/api/suspend", json={"suspended": False, "reason": "restored", "at": "2026-11-30T01:00:00Z"})


def test_a_job_resumes_after_the_process_forgets_it(client):
    _login(client)
    spec = runner.create_spec(
        {"legal_name": "Durable Co", "jurisdiction": "GB", "registration": "08821407"},
        [{"title": "Doc", "body": "x", "kind": "audited_accounts"}],
    )
    job = runner.create_job(spec["id"], "operator")
    first = runner.step(job["id"])
    assert first["event"]["stage"] == "research"
    job_id = job["id"]
    runner.JOBS.clear()
    runner.SPECS[:] = [item for item in runner.SPECS if item["id"] != spec["id"]]
    runner.load_persisted()
    assert runner.JOBS[job_id]["stage_index"] == 1
    assert runner.spec(spec["id"])["legal_name"] == "Durable Co"
    nxt = runner.step(job_id)
    assert nxt["event"]["stage"] == "propose"


def test_a_second_operator_shares_the_register(client):
    operators.create("second@example.com", "Second", "another-password")
    assert client.post("/api/logout").status_code == 200
    operator = _login(client, "second@example.com", "another-password")
    assert operator["name"] == "Second"
    rows = client.get("/api/counterparties").json()["counterparties"]
    assert len(rows) == 10


def test_the_console_asks_for_a_sign_in(client):
    page = client.get("/admin")
    assert page.status_code == 200
    assert "Sign in" in page.text
    assert 'id="email"' in page.text
    assert 'placeholder="X-Admin-Key"' not in page.text


def _publish_runtime_record():
    spec = runner.create_spec(
        {"legal_name": "Deletable Co", "jurisdiction": "GB"},
        [{"title": "Doc", "body": "x", "kind": "audited_accounts"}],
    )
    job = runner.create_job(spec["id"], "operator", mode="replay")
    job["stage_index"] = runner.STAGES.index("publish")
    return spec, runner.step(job["id"])["job"]["record_id"]


def test_the_new_mutations_refuse_the_admin_key(client):
    key = {"X-Admin-Key": "ci-key"}
    assert client.delete("/api/admin/specs/SPEC-01", headers=key).status_code == 401
    assert client.delete("/api/admin/counterparties/CP-0001", headers=key).status_code == 401
    response = client.post(
        "/api/admin/counterparties/CP-0001/disqualifiers/0/verify",
        json={"by": "someone"}, headers=key,
    )
    assert response.status_code == 401


def test_a_deleted_record_stays_deleted_and_keeps_its_id(client):
    _login(client)
    _, record_id = _publish_runtime_record()
    assert client.delete(f"/api/admin/counterparties/{record_id}").status_code == 200
    store.reload_from_database()
    assert store.get(record_id) is None
    _, next_id = _publish_runtime_record()
    assert next_id != record_id


def test_a_deleted_spec_stays_deleted(client):
    _login(client)
    spec, _ = _publish_runtime_record()
    assert client.delete(f"/api/admin/specs/{spec['id']}").status_code == 200
    runner.load_persisted()
    assert runner.spec(spec["id"]) is None


def test_verifying_a_finding_survives_reload_under_the_operator_name(client):
    _login(client)
    added = client.post(
        "/api/admin/counterparties/CP-0001/disqualifiers",
        json={"class": "sanctioned_entity", "basis": "Match.", "sources": ["EV-1010"]},
    )
    assert added.status_code == 200, added.text
    index = len(store.get("CP-0001")["disqualifier_candidates"]) - 1
    url = f"/api/admin/counterparties/CP-0001/disqualifiers/{index}/verify"
    assert client.post(url, json={"by": "someone-else"}).status_code == 422
    assert client.post(url, json={}).status_code == 200
    store.reload_from_database()
    assert store.get("CP-0001")["disqualifier_candidates"][index]["verified_by"] == "operator"


def test_the_pages_do_not_ask_for_a_key(client):
    page = client.get("/review")
    assert "const SESSION_AUTH = true" in page.text
    assert 'id="key"' not in page.text


def test_admin_reads_require_a_session(client):
    paths = ("/api/admin/specs", "/api/admin/jobs")
    for path in paths:
        assert client.get(path, headers={"X-Admin-Key": "ci-key"}).status_code == 401
    _login(client)
    for path in paths:
        assert client.get(path).status_code == 200
