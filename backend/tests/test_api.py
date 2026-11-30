"""API tests: the controls that only exist at the HTTP layer.

Auth, the fail-closed gate as served, the coverage ledger, and the regression gate.
These run against the same fixtures the demo serves, so a change that breaks the
demo breaks CI.
"""

import json
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

os.environ.setdefault("EVIDENCE_ADMIN_KEY", "test-key")

from app import main as app_module  # noqa: E402

KEY = "test-key"


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(app_module, "ADMIN_KEY", KEY)
    return TestClient(app_module.app)


def test_index_and_pages_render(client):
    for path in ["/", "/c/CP-0001", "/controls", "/failure-register", "/corrections",
                 "/evidence/EV-1001"]:
        r = client.get(path)
        assert r.status_code == 200, path
        assert "Evidence" in r.text or "evidence" in r.text


def test_unknown_counterparty_is_404(client):
    assert client.get("/c/CP-9999").status_code == 404
    assert client.get("/evidence/EV-9999").status_code == 404


def test_served_payload_carries_a_rule_for_every_figure(client):
    data = client.get("/api/counterparties").json()
    assert len(data["counterparties"]) == 10
    for c in data["counterparties"]:
        assert c["applied_rule"]
        for d in c["dimensions"]:
            assert d["applied_rule"]


def test_fail_closed_gate_as_served(client):
    """CP-0004 has a confirmed sanctions match and no verifier: never REJECTED."""
    c = client.get("/api/counterparty/CP-0004").json()
    assert c["verdict"] == "PENDING_VERIFICATION"


def test_verified_disqualifier_is_enforceable(client):
    c = client.get("/api/counterparty/CP-0005").json()
    assert c["verdict"] == "REJECTED"


def test_indeterminate_publishes_no_number(client):
    c = client.get("/api/counterparty/CP-0010").json()
    assert c["verdict"] == "INDETERMINATE"
    assert c["overall_score"] is None


def test_gate_passes_on_fixtures(client):
    g = client.get("/api/gate").json()["gate"]
    assert g["passed"] is True
    assert len(g["anchors"]) == 2


def test_coverage_is_measured_not_claimed(client):
    cov = client.get("/api/coverage").json()
    assert cov["fields_total"] == 50
    assert 0 < cov["field_coverage"] < 1


def test_mutation_requires_admin_key(client):
    assert client.post("/api/suspend", json={}).status_code == 403
    assert client.post("/api/suspend", json={},
                       headers={"X-Admin-Key": "wrong"}).status_code == 403


def test_unconfigured_server_never_treats_missing_key_as_match(client, monkeypatch):
    monkeypatch.setattr(app_module, "ADMIN_KEY", "")
    assert client.post("/api/suspend", json={},
                       headers={"X-Admin-Key": ""}).status_code == 503


def test_attestation_requires_a_named_reviewer(client):
    r = client.post("/api/attest/CP-0001/financial_stability", json={},
                    headers={"X-Admin-Key": KEY})
    assert r.status_code == 422
    ok = client.post("/api/attest/CP-0001/financial_stability", json={"by": "s.carolan"},
                     headers={"X-Admin-Key": KEY})
    assert ok.status_code == 200 and ok.json()["by"] == "s.carolan"


def test_kill_switch_records_the_decision(client):
    r = client.post("/api/suspend",
                    json={"suspended": True, "reason": "legal review", "at": "2026-09-17T21:53Z"},
                    headers={"X-Admin-Key": KEY})
    assert r.json()["publication_suspended"] is True
    log = app_module.STATE["suspension_log"]
    assert log[-1]["reason"] == "legal review"
    # put it back so other tests see the default state
    client.post("/api/suspend", json={"suspended": False}, headers={"X-Admin-Key": KEY})
