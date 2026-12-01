"""Persistence tests: runtime state survives a restart without touching the fixtures.

The store keeps a JSON snapshot of the *runtime delta* — records and evidence added
from the console, plus the corrections log — and the kill switch keeps its own file.
These tests pin that the fixtures stay read-only, that a restart restores the delta,
and that ``reset()`` clears it.
"""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app import main, store  # noqa: E402


@pytest.fixture(autouse=True)
def clean():
    store.reset()
    yield
    store.reset()


def _seed(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "RUNTIME_FILE", tmp_path / "runtime.json")
    store.load()
    store._load_runtime()


def _record(**overrides):
    rec = {
        "id": "CP-9999", "legal_name": "Runtime Co", "jurisdiction": "GB",
        "registration": "SYN-GB-999", "sector": "fintech",
        "dimensions": {}, "review": {}, "trace": {}, "corrections": [],
    }
    rec.update(overrides)
    return rec


def test_runtime_record_survives_restart(monkeypatch, tmp_path):
    _seed(monkeypatch, tmp_path)
    store.add(_record())
    assert (tmp_path / "runtime.json").exists()
    # a restart re-seeds fixtures, then overlays the runtime delta
    store.load()
    store._load_runtime()
    assert store.get("CP-9999")["legal_name"] == "Runtime Co"
    assert len(store.all_records()) == 11  # ten fixtures + one runtime record


def test_runtime_evidence_survives_restart(monkeypatch, tmp_path):
    _seed(monkeypatch, tmp_path)
    doc = {"id": "EV-R99999", "title": "Runtime doc", "issuer": "supplied",
           "date": "2026-11-30", "kind": "audited_accounts", "body": "body"}
    store.add_evidence(doc)
    store.load()
    store._load_runtime()
    assert store.evidence("EV-R99999")["title"] == "Runtime doc"


def test_fixtures_are_never_written_to_the_runtime_file(monkeypatch, tmp_path):
    _seed(monkeypatch, tmp_path)
    store.add(_record())
    snap = json.loads((tmp_path / "runtime.json").read_text())
    assert "CP-9999" in snap["records"]
    assert "CP-0001" not in snap["records"]
    assert "EV-1001" not in snap["evidence"]


def test_reset_clears_the_runtime_file(monkeypatch, tmp_path):
    _seed(monkeypatch, tmp_path)
    store.add(_record())
    assert (tmp_path / "runtime.json").exists()
    store.reset()
    assert not (tmp_path / "runtime.json").exists()
    assert len(store.all_records()) == 10


def test_a_corrupt_runtime_file_is_ignored(monkeypatch, tmp_path):
    (tmp_path / "runtime.json").write_text("{ not json")
    _seed(monkeypatch, tmp_path)
    assert len(store.all_records()) == 10  # fixtures still load


def test_a_disqualifier_overlay_survives_restart(monkeypatch, tmp_path):
    _seed(monkeypatch, tmp_path)
    finding = {"class": "sanctioned_entity", "basis": "b", "sources": ["EV-1010"],
               "verified_by": None, "verified_at": None}
    store.set_disqualifiers("CP-0001", [finding])
    assert "CP-0001" in json.loads((tmp_path / "runtime.json").read_text())["disqualifiers"]
    store.load()
    store._load_runtime()
    assert store.get("CP-0001")["disqualifier_candidates"] == [finding]


def test_the_overlay_never_writes_to_the_fixture(monkeypatch, tmp_path):
    _seed(monkeypatch, tmp_path)
    path = ROOT / "data" / "counterparties" / "CP-0001.json"
    before = path.read_text()
    store.set_disqualifiers("CP-0001", [{"class": "sanctioned_entity"}])
    assert path.read_text() == before


def test_reset_clears_the_disqualifier_overlay(monkeypatch, tmp_path):
    _seed(monkeypatch, tmp_path)
    store.set_disqualifiers("CP-0001", [{"class": "sanctioned_entity"}])
    store.reset()
    assert store.get("CP-0001")["disqualifier_candidates"] == []


def test_kill_switch_state_survives_restart(monkeypatch, tmp_path):
    monkeypatch.setattr(main, "STATE_FILE", tmp_path / "state.json")
    saved = dict(main.STATE)
    try:
        main.STATE["publication_suspended"] = True
        main.STATE["suspended_at"] = "2026-11-30T00:00:00Z"
        main.STATE["suspended_reason"] = "legal review"
        main.STATE["suspension_log"] = [
            {"suspended": True, "reason": "legal review", "at": "2026-11-30T00:00:00Z"}
        ]
        main._persist_state()
        reloaded = main._load_state()
        assert reloaded["publication_suspended"] is True
        assert reloaded["suspended_reason"] == "legal review"
        assert reloaded["suspension_log"][-1]["reason"] == "legal review"
    finally:
        main.STATE.clear()
        main.STATE.update(saved)


def test_store_delete_removes_runtime_record_and_its_evidence():
    store.add_evidence({"id": "EV-X1", "title": "t", "kind": "attestation", "body": "x"})
    store.add({"id": "CP-X1", "legal_name": "X Corp", "document_ids": ["EV-X1"]})
    assert store.get("CP-X1") is not None
    assert store.evidence("EV-X1") is not None
    assert store.delete("CP-X1") is True
    assert store.get("CP-X1") is None
    assert store.evidence("EV-X1") is None
    # a fixture record is read-only
    assert store.delete("CP-0001") is False
    assert store.get("CP-0001") is not None


def test_attest_records_a_named_review_in_the_overlay():
    store.attest("CP-0002", "operational_resilience", "s.tester")
    rec = store.get("CP-0002")
    assert rec["review"]["operational_resilience"]["state"] == "human_reviewed"
    assert rec["review"]["operational_resilience"]["by"] == "s.tester"


def test_verify_disqualifier_records_a_named_verifier():
    store.set_disqualifiers("CP-0002", [{
        "class": "shell_ownership", "basis": "opaque structure", "sources": [],
        "verified_by": None, "verified_at": None,
    }])
    rec = store.verify_disqualifier("CP-0002", 0, "s.tester")
    assert rec["disqualifier_candidates"][0]["verified_by"] == "s.tester"
    assert rec["disqualifier_candidates"][0]["verified_at"] is not None

def test_is_fixture_distinguishes_runtime_records():
    assert store.is_fixture("CP-0001") is True
    store.add({"id": "CP-X9", "legal_name": "Runtime X", "document_ids": []})
    assert store.is_fixture("CP-X9") is False
