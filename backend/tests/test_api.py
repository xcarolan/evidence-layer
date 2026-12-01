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
from app import store  # noqa: E402
from app.scoring import rubric_fingerprint  # noqa: E402

KEY = "test-key"


@pytest.fixture(autouse=True)
def clean_store():
    """The disqualifier writer mutates the runtime overlay; no test may inherit that."""
    store.reset()
    yield
    store.reset()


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


def test_the_gate_reports_the_rubric_it_runs_under(client):
    g = client.get("/api/gate").json()["gate"]
    assert g["passed"] is True
    assert g["config"]["rubric_sha"] == rubric_fingerprint()
    assert g["config"]["prompt_version"].startswith("prompt-")
    assert g["drift"] == []


def test_a_run_is_refused_when_the_rubric_drifted(client, monkeypatch, tmp_path):
    """Fail closed: no run starts under a rubric nobody baselined."""
    from app import gate

    stale = tmp_path / "baseline.json"
    stale.write_text(json.dumps({"rubric_sha": "0" * 64}))
    monkeypatch.setattr(gate, "BASELINE_PATH", stale)
    r = client.post("/api/admin/jobs", json={"spec_id": "SPEC-01"},
                    headers={"X-Admin-Key": KEY})
    assert r.status_code == 409
    assert "rubric" in r.json()["detail"].lower()


def test_publication_suspension_withholds_served_output(client):
    """C10 is an enforcement, not a banner: the payload loses the numbers, not the styling."""
    assert client.post("/api/suspend",
                       json={"suspended": True, "reason": "legal review",
                             "at": "2026-11-30T00:00:00Z"},
                       headers={"X-Admin-Key": KEY}).status_code == 200
    try:
        data = client.get("/api/counterparties").json()
        assert data["publication_suspended"] is True
        for c in data["counterparties"]:
            assert c["verdict"] == "SUSPENDED"
            assert c["overall_score"] is None
            assert c["dimensions"] == []
            assert c["disqualifiers"] == []
        one = client.get("/api/counterparty/CP-0001").json()
        assert one["verdict"] == "SUSPENDED" and one["overall_score"] is None
        # The pipeline and its ledger keep running behind the switch.
        assert client.get("/api/coverage").json()["fields_total"] == 50
        assert client.get("/").status_code == 200
        assert client.get("/c/CP-0001").status_code == 200
    finally:
        client.post("/api/suspend", json={"suspended": False}, headers={"X-Admin-Key": KEY})
    assert client.get("/api/counterparty/CP-0001").json()["verdict"] == "LOW_RISK"


def test_a_finding_sourced_to_commentary_is_refused(client):
    """C7 at the write path: EV-1009 is adverse media, not an official sanctions record."""
    r = client.post("/api/admin/counterparties/CP-0001/disqualifiers",
                    json={"class": "sanctioned_entity", "basis": "reads as sanctioned",
                          "sources": ["EV-1009"]},
                    headers={"X-Admin-Key": KEY})
    assert r.status_code == 422
    assert "official record" in r.json()["detail"]
    # and nothing entered the ledger
    assert client.get("/api/counterparty/CP-0001").json()["verdict"] == "LOW_RISK"


def test_an_unverified_finding_is_admitted_and_stays_pending(client):
    r = client.post("/api/admin/counterparties/CP-0001/disqualifiers",
                    json={"class": "sanctioned_entity",
                          "basis": "Match confirmed by incorporation date and address.",
                          "sources": ["EV-1010"]},
                    headers={"X-Admin-Key": KEY})
    assert r.status_code == 200
    assert r.json()["verdict"] == "PENDING_VERIFICATION"
    assert client.get("/api/counterparty/CP-0001").json()["verdict"] == "PENDING_VERIFICATION"


def test_a_verified_finding_becomes_enforceable(client):
    r = client.post("/api/admin/counterparties/CP-0001/disqualifiers",
                    json={"class": "sanctioned_entity",
                          "basis": "Match confirmed by incorporation date and address.",
                          "sources": ["EV-1010"],
                          "verified_by": "s.carolan",
                          "verified_at": "2026-11-30T12:00:00Z"},
                    headers={"X-Admin-Key": KEY})
    assert r.status_code == 200
    assert r.json()["verdict"] == "REJECTED"
    assert "categorical_override" in r.json()["applied_rule"]


def test_a_verifier_without_a_timestamp_is_refused(client):
    r = client.post("/api/admin/counterparties/CP-0001/disqualifiers",
                    json={"class": "sanctioned_entity", "basis": "b",
                          "sources": ["EV-1010"], "verified_by": "s.carolan"},
                    headers={"X-Admin-Key": KEY})
    assert r.status_code == 422
    assert "timestamp" in r.json()["detail"]


def test_the_disqualifier_write_path_requires_the_admin_key(client):
    assert client.post("/api/admin/counterparties/CP-0001/disqualifiers",
                       json={"class": "sanctioned_entity"}).status_code == 403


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


def test_delete_spec_route(client):
    from app import runner
    s = runner.create_spec({"legal_name": "Acme Inc"}, research=True)
    r = client.delete(f"/api/admin/specs/{s['id']}", headers={"X-Admin-Key": KEY})
    assert r.status_code == 200
    assert runner.spec(s["id"]) is None
    # a fixture spec is not deletable
    r = client.delete("/api/admin/specs/SPEC-01", headers={"X-Admin-Key": KEY})
    assert r.status_code == 404
    # no key -> 403
    r = client.delete("/api/admin/specs/SPEC-01")
    assert r.status_code == 403


def test_delete_counterparty_route(client):
    store.add_evidence({"id": "EV-X1", "title": "t", "kind": "attestation", "body": "x"})
    store.add({"id": "CP-X1", "legal_name": "X Corp", "document_ids": ["EV-X1"]})
    r = client.delete("/api/admin/counterparties/CP-X1", headers={"X-Admin-Key": KEY})
    assert r.status_code == 200
    assert store.get("CP-X1") is None
    # a fixture counterparty is not deletable
    r = client.delete("/api/admin/counterparties/CP-0001", headers={"X-Admin-Key": KEY})
    assert r.status_code == 404


def test_review_queue_reports_pending_work(client):
    r = client.get("/api/review")
    assert r.status_code == 200
    d = r.json()
    items = {i["counterparty"]: i for i in d["items"]}
    assert "CP-0002" in items
    fields = [f["dimension"] for f in items["CP-0002"]["pending_fields"]]
    assert "operational_resilience" in fields
    assert d["counts"]["pending_fields"] >= 1


def test_attest_endpoint_persists(client):
    r = client.post("/api/attest/CP-0002/operational_resilience",
                    json={"by": "tester"}, headers={"X-Admin-Key": KEY})
    assert r.status_code == 200
    assert "operational_resilience" in r.json()["reviewed_dimensions"]
    # fully reviewed now, so CP-0002 drops out of the queue
    q = client.get("/api/review").json()
    assert "CP-0002" not in [i["counterparty"] for i in q["items"]]


def test_verify_disqualifier_route(client):
    store.set_disqualifiers("CP-0002", [{
        "class": "shell_ownership", "basis": "opaque structure", "sources": [],
        "verified_by": None, "verified_at": None,
    }])
    r = client.post("/api/admin/counterparties/CP-0002/disqualifiers/0/verify",
                    json={"by": "tester"}, headers={"X-Admin-Key": KEY})
    assert r.status_code == 200
    assert r.json()["verdict"] == "REJECTED"
    assert store.get("CP-0002")["disqualifier_candidates"][0]["verified_by"] == "tester"

def test_markdown_lite_renders_evidence_bodies():
    html = app_module.md("## H\n\n**bold** and *italic* and `code`\n\n- a\n- b\n\n1. one")
    assert "<h2>H</h2>" in html
    assert "<strong>bold</strong>" in html
    assert "<em>italic</em>" in html
    assert "<code>code</code>" in html
    assert "<ul>" in html and "<li>a</li>" in html
    assert "<ol>" in html and "<li>one</li>" in html
    # no HTML injection
    assert "<script>" not in app_module.md("<script>x</script>")

def test_evidence_page_renders_body_as_html(client):
    r = client.get("/evidence/EV-1001")
    assert r.status_code == 200
    assert "<p>" in r.text           # the md filter output must not be auto-escaped
    assert "&lt;p&gt;" not in r.text


def test_review_queue_is_withheld_while_suspended(client, monkeypatch):
    monkeypatch.setitem(app_module.STATE, "publication_suspended", True)
    d = client.get("/api/review").json()
    assert d["publication_suspended"] is True
    assert d["items"] == []
    assert set(d["counts"].values()) == {0}


@pytest.mark.parametrize("url", [
    "javascript:alert(1)", "JavaScript:alert(1)", "data:text/html,x", "vbscript:x",
    " javascript:alert(1)", "\x01javascript:alert(1)",
])
def test_markdown_links_refuse_script_schemes(url):
    html = app_module.md(f"see [the source]({url}) now")
    assert "href" not in html
    assert "the source" in html


@pytest.mark.parametrize("url", [
    "https://example.com/a?b=1&c=2", "http://example.com", "mailto:a@example.com",
    "/evidence/EV-1001", "#top",
])
def test_markdown_links_keep_safe_urls(url):
    assert "<a href=" in app_module.md(f"[x]({url})")
