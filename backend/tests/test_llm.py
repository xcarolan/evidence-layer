"""Tests for the live-proposal boundary.

The model call itself is not worth testing — it is someone else's service. What must be
tested is the fence around it: a proposal that cites evidence it was not given, or claims
a score with no source, must never become a record.
"""

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

os.environ.setdefault("EVIDENCE_ADMIN_KEY", "test-key")

from app import llm, runner, store  # noqa: E402
from app.scoring import load_anchors  # noqa: E402

ANCHORS = load_anchors(ROOT / "data" / "anchors.json")
ALLOWED = {"EV-1001", "EV-1002"}


def good(score=1, sources=("EV-1001",)):
    return {"dimensions": {
        dim: {"score": score, "confidence": "medium", "summary": "ok", "sources": list(sources)}
        for dim in ANCHORS["dimensions"]
    }}


def test_a_proposal_citing_unknown_evidence_is_refused():
    bad = good()
    bad["dimensions"]["financial_stability"]["sources"] = ["EV-9999"]
    problems = llm._validate(bad["dimensions"], ANCHORS, ALLOWED)
    assert any("unidentified evidence" in p for p in problems)


def test_a_score_with_no_source_is_refused():
    bad = good()
    bad["dimensions"]["data_protection"]["sources"] = []
    problems = llm._validate(bad["dimensions"], ANCHORS, ALLOWED)
    assert any("cites no evidence" in p for p in problems)


def test_a_missing_dimension_is_refused():
    bad = good()
    del bad["dimensions"]["operational_resilience"]
    problems = llm._validate(bad["dimensions"], ANCHORS, ALLOWED)
    assert any("missing dimension" in p for p in problems)


def test_an_out_of_range_score_is_refused():
    bad = good()
    bad["dimensions"]["financial_stability"]["score"] = 7
    problems = llm._validate(bad["dimensions"], ANCHORS, ALLOWED)
    assert any("integer -2..2" in p for p in problems)


def test_a_summary_admitting_absence_cannot_carry_a_score():
    """The Luthor failure: score 0 on an anchor that meant 'no data'."""
    bad = good()
    bad["dimensions"]["financial_stability"]["score"] = 0
    bad["dimensions"]["financial_stability"]["summary"] = (
        "No financial statements or audit opinions have been provided."
    )
    problems = llm._validate(bad["dimensions"], ANCHORS, ALLOWED)
    assert any("must be null" in p for p in problems)


def test_a_normally_worded_zero_is_accepted():
    ok = good()
    ok["dimensions"]["ownership_transparency"]["score"] = 0
    ok["dimensions"]["ownership_transparency"]["summary"] = (
        "Some holders are identified but the chain above them is not fully traceable."
    )
    assert llm._validate(ok["dimensions"], ANCHORS, ALLOWED) == []


def test_a_legitimate_negative_with_incidental_wording_is_accepted():
    """'Plan exists but untested' naturally says 'no evidence' — of testing, not of the plan."""
    ok = good()
    ok["dimensions"]["operational_resilience"]["score"] = -1
    ok["dimensions"]["operational_resilience"]["summary"] = (
        "A business continuity plan is listed in the trust portal, but there is no evidence "
        "of it ever being tested, and no recovery objectives are published."
    )
    assert llm._validate(ok["dimensions"], ANCHORS, ALLOWED) == []


def test_null_with_no_sources_is_allowed():
    """Refusing to score is always permitted; that is the whole point."""
    ok = good()
    ok["dimensions"]["operational_resilience"] = {
        "score": None, "confidence": "low", "summary": "no evidence supplied", "sources": []
    }
    assert llm._validate(ok["dimensions"], ANCHORS, ALLOWED) == []


def test_a_clean_proposal_passes():
    assert llm._validate(good()["dimensions"], ANCHORS, ALLOWED) == []


def test_propose_repairs_one_bad_response(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr(llm, "available", lambda: True)
    calls = []

    def fake_call(system, user, model):
        calls.append(user)
        if len(calls) == 1:
            bad = good()
            bad["dimensions"]["financial_stability"]["sources"] = ["EV-INVENTED"]
            return {"data": bad, "usage": {"input_tokens": 10, "output_tokens": 5},
                    "raw_model": "test-model"}
        return {"data": good(), "usage": {"input_tokens": 12, "output_tokens": 6},
                "raw_model": "test-model"}

    monkeypatch.setattr(llm, "_call", fake_call)
    res = llm.propose(ANCHORS, {"legal_name": "X", "jurisdiction": "GB", "sector": "s"},
                      [{"id": i, "title": "t", "issuer": "i", "date": "2026-01-01",
                        "kind": "k", "body": "b"} for i in ALLOWED])
    assert res["attempts"] == 2
    assert "EV-INVENTED" in calls[1]  # the repair turn names the violation


def test_propose_gives_up_after_two_refusals(monkeypatch):
    monkeypatch.setattr(llm, "available", lambda: True)

    def always_bad(system, user, model):
        bad = good()
        bad["dimensions"]["financial_stability"]["sources"] = ["EV-INVENTED"]
        return {"data": bad, "usage": {}, "raw_model": "test-model"}

    monkeypatch.setattr(llm, "_call", always_bad)
    with pytest.raises(llm.ProposalError):
        llm.propose(ANCHORS, {"legal_name": "X", "jurisdiction": "GB", "sector": "s"},
                    [{"id": i, "title": "t", "issuer": "i", "date": "2026-01-01",
                      "kind": "k", "body": "b"} for i in ALLOWED])


def test_no_key_means_replay_not_a_failed_call(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("EVIDENCE_PROVIDER", raising=False)
    assert llm.provider() == "replay"
    assert llm.available() is False


@pytest.fixture(autouse=True)
def clean():
    runner.reset()
    yield
    runner.reset()


def test_a_supplied_counterparty_becomes_a_runnable_spec():
    spec = runner.create_spec(
        {"legal_name": "Example Ltd", "jurisdiction": "IE", "sector": "logistics"},
        [{"title": "Filed accounts", "body": "Turnover EUR 12m."},
         {"title": "Register", "body": "Two directors."}],
    )
    assert spec["live"] is True
    assert len(spec["document_ids"]) == 2
    assert all(store.evidence(i) for i in spec["document_ids"])
    job = runner.create_job(spec["id"], mode="replay")
    assert job["mode"] == "replay"


def test_live_job_falls_back_to_replay_without_a_provider(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("EVIDENCE_PROVIDER", raising=False)
    spec = runner.create_spec({"legal_name": "Example Ltd"},
                              [{"title": "Doc", "body": "text"}])
    job = runner.create_job(spec["id"], mode="live")
    assert job["mode"] == "replay"


def test_reset_removes_supplied_counterparties():
    before = len(runner.SPECS)
    runner.create_spec({"legal_name": "Example Ltd"}, [{"title": "Doc", "body": "text"}])
    assert len(runner.SPECS) == before + 1
    runner.reset()
    assert len(runner.SPECS) == before
