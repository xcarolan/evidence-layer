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
from app.scoring import assess, load_anchors  # noqa: E402

ANCHORS = load_anchors(ROOT / "data" / "anchors.json")
ALLOWED = {"EV-1001", "EV-1002"}


def mechanical(dim: str) -> dict | None:
    return ANCHORS["dimensions"][dim].get("mechanical")


def good(score=1, sources=("EV-1001",)):
    dims = {}
    for dim in ANCHORS["dimensions"]:
        if mechanical(dim):
            dims[dim] = {"facts": {"independent_attestation_current": True},
                         "confidence": "medium", "summary": "ok", "sources": list(sources)}
        else:
            dims[dim] = {"score": score, "confidence": "medium", "summary": "ok",
                         "sources": list(sources)}
    return {"dimensions": dims}


def test_a_proposal_citing_unknown_evidence_is_refused():
    bad = good()
    bad["dimensions"]["financial_stability"]["sources"] = ["EV-9999"]
    problems = llm._validate(bad["dimensions"], ANCHORS, ALLOWED)
    assert any("unidentified evidence" in p for p in problems)


def test_a_score_with_no_source_is_refused():
    bad = good()
    bad["dimensions"]["financial_stability"]["sources"] = []
    problems = llm._validate(bad["dimensions"], ANCHORS, ALLOWED)
    assert any("cites no evidence" in p for p in problems)


def test_a_mechanical_dimension_may_not_carry_a_score():
    """The fence is that the digit is not the model's to supply at all."""
    bad = good()
    bad["dimensions"]["data_protection"]["score"] = 2
    problems = llm._validate(bad["dimensions"], ANCHORS, ALLOWED)
    assert any("must not carry a score" in p for p in problems)


def test_a_mechanical_dimension_must_cite_evidence_for_its_facts():
    bad = good()
    bad["dimensions"]["data_protection"]["sources"] = []
    problems = llm._validate(bad["dimensions"], ANCHORS, ALLOWED)
    assert any("facts claimed with no cited evidence" in p for p in problems)


def test_an_unknown_fact_name_is_refused():
    bad = good()
    bad["dimensions"]["data_protection"]["facts"] = {"vibes": True}
    problems = llm._validate(bad["dimensions"], ANCHORS, ALLOWED)
    assert any("unknown fact" in p for p in problems)


def test_the_prompt_asks_a_mechanical_dimension_for_facts_not_an_anchor():
    docs = [{"id": "EV-1", "title": "SOC 2", "issuer": "i", "date": "2026-01-01",
             "kind": "attestation", "body": "SOC 2 Type II."}]
    prompt = llm.build_prompt(ANCHORS, {"legal_name": "T"}, docs, ["data_protection"])
    assert "DO NOT CHOOSE AN ANCHOR" in prompt
    assert "independent_attestation_current" in prompt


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


def _bundle():
    """One document per dimension, each of the class that dimension requires."""
    docs, ids = [], {}
    for i, (dim, d) in enumerate(ANCHORS["dimensions"].items(), start=1):
        eid = f"EV-{7000 + i}"
        docs.append({"id": eid, "title": f"{dim} source", "issuer": "i", "date": "2026-01-01",
                     "kind": d["requires"][0], "body": "body"})
        ids[dim] = eid
    return docs, ids


def _proposal(ids, score=1):
    dims = {}
    for dim, eid in ids.items():
        if mechanical(dim):
            dims[dim] = {"facts": {"independent_attestation_current": True},
                         "confidence": "medium", "summary": "ok", "sources": [eid]}
        else:
            dims[dim] = {"score": score, "confidence": "medium", "summary": "ok",
                         "sources": [eid]}
    return {"dimensions": dims}


def test_propose_repairs_one_bad_response(monkeypatch):
    monkeypatch.setattr(llm, "available", lambda: True)
    docs, ids = _bundle()
    calls = []

    def fake_call(system, user, model):
        calls.append(user)
        if len(calls) == 1:
            bad = _proposal(ids)
            bad["dimensions"]["financial_stability"]["sources"] = ["EV-INVENTED"]
            return {"data": bad, "usage": {}, "raw_model": "test-model", "cost_usd": 0.0}
        return {"data": _proposal(ids), "usage": {}, "raw_model": "test-model", "cost_usd": 0.0}

    monkeypatch.setattr(llm, "_call", fake_call)
    res = llm.propose(ANCHORS, {"legal_name": "X", "jurisdiction": "GB", "sector": "s"}, docs)
    assert res["attempts"] == 2
    assert "EV-INVENTED" in calls[1]  # the repair turn names the violation


def test_propose_gives_up_after_two_refusals(monkeypatch):
    monkeypatch.setattr(llm, "available", lambda: True)
    docs, ids = _bundle()

    def always_bad(system, user, model):
        bad = _proposal(ids)
        bad["dimensions"]["financial_stability"]["sources"] = ["EV-INVENTED"]
        return {"data": bad, "usage": {}, "raw_model": "test-model", "cost_usd": 0.0}

    monkeypatch.setattr(llm, "_call", always_bad)
    with pytest.raises(llm.ProposalError):
        llm.propose(ANCHORS, {"legal_name": "X", "jurisdiction": "GB", "sector": "s"}, docs)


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


def test_watson_downgrades_an_anchor_it_cannot_confirm(monkeypatch):
    """The producer's own confidence must not survive an independent refusal."""
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "coverage", lambda anchors, evidence:
                        {d: [{"id": "EV-1", "kind": "x"}] for d in anchors["dimensions"]})
    monkeypatch.setattr(llm, "propose", lambda anchors, entity, evidence, dims=None, feedback=None: {
        "dimensions": {d: {"score": 1, "confidence": "high", "summary": "looks fine", "sources": ["EV-1"]}
                       for d in dims},
        "attempts": 1, "model": "producer", "prompt_hash": "h", "usage": {}, "cost_usd": 0.01,
        "evidence_ids": ["EV-1"]})
    monkeypatch.setattr(llm, "validate_proposal", lambda anchors, entity, evidence, dims:
                        {"checks": {d: {"verdict": "insufficient", "reason": "was never screened"}
                                    for d in dims},
                         "usage": {}, "cost_usd": 0.01, "model": "watson"})

    spec = runner.create_spec({"legal_name": "T"}, [{"title": "Doc", "body": "x", "kind": "attestation"}])
    job = runner.create_job(spec["id"], mode="live")
    runner.step(job["id"])   # research
    runner.step(job["id"])   # propose
    result = runner.step(job["id"])  # validate

    assert result["event"]["ok"] is False
    assert job["validation"]["downgraded"]
    for dim in job["validation"]["downgraded"]:
        assert spec["dimensions"][dim]["score"] is None
        assert spec["dimensions"][dim]["producer_score"] == 1  # audit trail keeps it
        assert "not upheld" in spec["dimensions"][dim]["summary"]


def test_watson_confirmations_survive(monkeypatch):
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "coverage", lambda anchors, evidence:
                        {d: [{"id": "EV-1", "kind": "x"}] for d in anchors["dimensions"]})
    monkeypatch.setattr(llm, "propose", lambda anchors, entity, evidence, dims=None, feedback=None: {
        "dimensions": {d: {"score": 1, "confidence": "high", "summary": "ok", "sources": ["EV-1"]}
                       for d in dims},
        "attempts": 1, "model": "producer", "prompt_hash": "h", "usage": {}, "cost_usd": 0.01,
        "evidence_ids": ["EV-1"]})
    monkeypatch.setattr(llm, "validate_proposal", lambda anchors, entity, evidence, dims:
                        {"checks": {d: {"verdict": "confirmed", "reason": "supported"}
                                    for d in dims},
                         "usage": {}, "cost_usd": 0.01, "model": "watson"})

    spec = runner.create_spec({"legal_name": "T"}, [{"title": "Doc", "body": "x", "kind": "attestation"}])
    job = runner.create_job(spec["id"], mode="live")
    runner.step(job["id"]); runner.step(job["id"]); result = runner.step(job["id"])
    assert result["event"]["ok"] is True
    assert job["validation"]["downgraded"] == []


def _live_run(monkeypatch, checks):
    """Drive a live job end to end with the model boundary stubbed at the same seams."""
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "coverage", lambda anchors, evidence:
                        {d: [{"id": "EV-1", "kind": "x"}] for d in anchors["dimensions"]})

    def fake_propose(anchors, entity, evidence, dims=None, feedback=None):
        out = {}
        for d in dims:
            if anchors["dimensions"][d].get("mechanical"):
                out[d] = {"facts": {"independent_attestation_current": True,
                                    "surveillance_audit_passed_current_cycle": True},
                          "confidence": "high", "summary": "attested", "sources": ["EV-1"]}
            else:
                out[d] = {"score": 1, "confidence": "high", "summary": "ok", "sources": ["EV-1"]}
        return {"dimensions": out, "attempts": 1, "model": "producer", "prompt_hash": "h",
                "usage": {}, "cost_usd": 0.01, "evidence_ids": ["EV-1"]}

    monkeypatch.setattr(llm, "propose", fake_propose)
    monkeypatch.setattr(llm, "validate_proposal", lambda anchors, entity, evidence, dims:
                        {"checks": checks, "usage": {}, "cost_usd": 0.01, "model": "watson"})
    spec = runner.create_spec(
        {"legal_name": "T", "jurisdiction": "GB", "registration": "08821407"},
        [{"title": "Doc", "body": "x", "kind": "attestation"}])
    job = runner.create_job(spec["id"], mode="live")
    for _ in range(8):
        if runner.step(job["id"])["done"]:
            break
    return job, spec, assess(store.get(job["record_id"]), ANCHORS)


def test_a_live_run_scores_a_mechanical_dimension_from_facts(monkeypatch):
    """The whole claim end to end: the model supplies facts, code publishes the anchor."""
    checks = {d: {"verdict": "confirmed", "reason": "ok"} for d in ANCHORS["dimensions"]}
    job, spec, a = _live_run(monkeypatch, checks)
    dim = next(d for d in a["dimensions"] if d["dimension"] == "data_protection")
    assert dim["score"] == 2
    assert "rule=mechanical" in dim["applied_rule"]
    assert dim["mechanical"]["why"] == "attested_and_audited"
    assert a["overall_score"] is not None


def test_watson_can_refuse_a_facts_claim_and_the_dimension_is_then_unscored(monkeypatch):
    checks = {d: {"verdict": "confirmed", "reason": "ok"} for d in ANCHORS["dimensions"]}
    checks["data_protection"] = {"verdict": "insufficient",
                                 "reason": "no attestation in the bundle"}
    job, spec, a = _live_run(monkeypatch, checks)
    dim = next(d for d in a["dimensions"] if d["dimension"] == "data_protection")
    assert dim["score"] is None
    # The refusal is recorded where a reviewer looks: the summary names Watson, and the
    # claimed facts survive only as audit provenance.
    assert dim["summary"].startswith("[Watson: insufficient]")
    stored = store.get(job["record_id"])["dimensions"]["data_protection"]
    assert stored["facts"] == {} and stored["producer_facts"]["independent_attestation_current"] is True


def test_a_validator_that_cannot_run_fails_the_job(monkeypatch):
    """Silently passing an unvalidated proposal is the worst possible outcome."""
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "coverage", lambda anchors, evidence:
                        {d: [{"id": "EV-1", "kind": "x"}] for d in anchors["dimensions"]})
    monkeypatch.setattr(llm, "propose", lambda anchors, entity, evidence, dims=None, feedback=None: {
        "dimensions": {d: {"score": 1, "confidence": "high", "summary": "ok", "sources": ["EV-1"]}
                       for d in dims},
        "attempts": 1, "model": "producer", "prompt_hash": "h", "usage": {}, "cost_usd": 0.01,
        "evidence_ids": ["EV-1"]})

    def boom(*a, **k):
        raise llm.ProposalError("validator unavailable")

    monkeypatch.setattr(llm, "validate_proposal", boom)
    spec = runner.create_spec({"legal_name": "T"}, [{"title": "Doc", "body": "x", "kind": "attestation"}])
    job = runner.create_job(spec["id"], mode="live")
    runner.step(job["id"]); runner.step(job["id"]); runner.step(job["id"])
    assert job["status"] == "failed"


def test_validation_runs_before_scoring():
    """Watson must be able to stop a bad anchor before code turns it into a score."""
    assert runner.STAGES.index("validate") < runner.STAGES.index("compute")


def test_coverage_is_computed_from_document_class_not_model_opinion():
    docs = [{"id": "EV-1", "kind": "attestation"}, {"id": "EV-2", "kind": "marketing"}]
    cov = llm.coverage(ANCHORS, docs)
    assert [e["id"] for e in cov["data_protection"]] == ["EV-1"]
    assert cov["sanctions_adverse_media"] == []
    assert cov["financial_stability"] == []


def test_propose_is_never_asked_about_an_unqualified_dimension(monkeypatch):
    monkeypatch.setattr(llm, "available", lambda: True)
    seen = {}

    def fake_call(system, user, model):
        seen["prompt"] = user
        return {"data": {"dimensions": {"data_protection": {
            "facts": {"independent_attestation_current": True},
            "confidence": "medium", "summary": "ok", "sources": ["EV-1"]}}},
            "usage": {}, "raw_model": "m", "cost_usd": 0.0}

    monkeypatch.setattr(llm, "_call", fake_call)
    res = llm.propose(ANCHORS, {"legal_name": "T", "jurisdiction": "US", "sector": "s"},
                      [{"id": "EV-1", "title": "SOC 2", "issuer": "i", "date": "2026-01-01",
                        "kind": "attestation", "body": "SOC 2 Type II, report available."}])
    assert list(res["dimensions"]) == ["data_protection"]
    assert "sanctions_adverse_media" not in seen["prompt"]


def test_no_qualifying_evidence_means_no_model_call(monkeypatch):
    monkeypatch.setattr(llm, "available", lambda: True)

    def never(system, user, model):
        raise AssertionError("the model must not be called")

    monkeypatch.setattr(llm, "_call", never)
    res = llm.propose(ANCHORS, {"legal_name": "T"}, [{"id": "EV-9", "title": "x", "issuer": "i",
                                                      "date": "2026-01-01", "kind": "marketing",
                                                      "body": "b"}])
    assert res["dimensions"] == {}
    assert res["attempts"] == 0


def test_cost_comes_from_the_provider_not_from_a_guess(monkeypatch):
    """Invariant 8: a record's cost is what the provider charged, summed across both passes."""
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "coverage", lambda anchors, evidence:
                        {d: [{"id": "EV-1", "kind": "x"}] for d in anchors["dimensions"]})
    monkeypatch.setattr(llm, "propose", lambda anchors, entity, evidence, dims=None, feedback=None: {
        "dimensions": {d: {"score": 1, "confidence": "high", "summary": "ok", "sources": ["EV-1"]}
                       for d in dims},
        "attempts": 1, "model": "producer", "prompt_hash": "h", "usage": {},
        "cost_usd": 0.0123, "evidence_ids": ["EV-1"]})
    monkeypatch.setattr(llm, "validate_proposal", lambda anchors, entity, evidence, dims:
                        {"checks": {d: {"verdict": "confirmed", "reason": "ok"} for d in dims},
                         "usage": {}, "cost_usd": 0.0040, "model": "watson"})

    spec = runner.create_spec(
        {"legal_name": "T", "jurisdiction": "GB", "registration": "08821407"},
        [{"title": "Doc", "body": "x", "kind": "attestation"}])
    job = runner.create_job(spec["id"], mode="live")
    for _ in range(8):
        result = runner.step(job["id"])
        if result["done"]:
            break
    rec = store.get(job["record_id"])
    assert rec["trace"]["cost_usd"] == 0.0163  # proposal + validator, not a guess
    assert rec["trace"]["mode"] == "live"


def test_anchor_version_is_read_from_the_rubric_file():
    """Invariant 12: the version in applied_rule strings comes from the rubric, not a constant."""
    import json

    from app import scoring

    rubric = json.loads((ROOT / "data" / "anchors.json").read_text())
    assert scoring.ANCHOR_VERSION == rubric["version"]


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


def test_live_calls_are_pinned_for_reproducibility(monkeypatch):
    """temperature 0 + a fixed seed make a live call a function of its input (F10)."""
    monkeypatch.setenv("OPENROUTER_API_KEY", "k")
    monkeypatch.setenv("EVIDENCE_PROVIDER", "openrouter")
    captured = {}

    class _Resp:
        status_code = 200

        def json(self):
            return {"choices": [{"message": {"content": '{"dimensions": {}}'}}],
                    "model": "m", "usage": {}}

    class _Client:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def post(self, url, json=None, **k):
            captured["payload"] = json
            return _Resp()

    monkeypatch.setattr(llm.httpx, "Client", _Client)
    llm._call_openrouter("sys", "user", "test/model")
    assert captured["payload"]["temperature"] == 0
    assert captured["payload"]["seed"] == llm.DETERMINISTIC_SEED

def test_refused_anchor_is_reanchored_to_a_supportable_score(monkeypatch):
    """A refused over-reach gets one bounded chance to land a lower, supportable anchor."""
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "coverage", lambda anchors, evidence:
                        {d: [{"id": "EV-1", "kind": "x"}] if d == "financial_stability" else []
                         for d in anchors["dimensions"]})

    propose_calls = {"n": 0}
    def fake_propose(anchors, entity, evidence, dims=None, feedback=None):
        propose_calls["n"] += 1
        score = 0 if feedback else 2   # re-anchor lands one lower
        return {"dimensions": {d: {"score": score, "confidence": "high", "summary": "s",
                                   "sources": ["EV-1"]} for d in (dims or [])},
                "attempts": 1, "model": "producer", "prompt_hash": "h", "usage": {},
                "cost_usd": 0.01, "evidence_ids": ["EV-1"]}

    monkeypatch.setattr(llm, "propose", fake_propose)

    validate_calls = {"n": 0}
    def fake_validate(anchors, entity, evidence, dims):
        validate_calls["n"] += 1
        verdict = "unsupported" if validate_calls["n"] == 1 else "confirmed"
        reason = "over-reached" if validate_calls["n"] == 1 else "supported"
        return {"checks": {d: {"verdict": verdict, "reason": reason} for d in dims},
                "usage": {}, "cost_usd": 0.01, "model": "watson"}

    monkeypatch.setattr(llm, "validate_proposal", fake_validate)

    spec = runner.create_spec({"legal_name": "T"},
                              [{"title": "Doc", "body": "x", "kind": "audited_accounts"}])
    job = runner.create_job(spec["id"], mode="live")
    runner.step(job["id"]); runner.step(job["id"]); result = runner.step(job["id"])

    # survived at the lower anchor instead of being nulled
    assert spec["dimensions"]["financial_stability"]["score"] == 0
    assert result["event"]["ok"] is True
    assert "re-anchored" in result["event"]["detail"]
    assert propose_calls["n"] == 2
    assert validate_calls["n"] == 2



def _run_validate(monkeypatch, *replies):
    """Drive a live job through validate. Each reply is one Watson pass's `checks`."""
    dims = ("financial_stability", "operational_resilience")
    monkeypatch.setattr(llm, "available", lambda: True)
    monkeypatch.setattr(llm, "coverage", lambda anchors, evidence:
                        {d: [{"id": "EV-1", "kind": "x"}] if d in dims else []
                         for d in anchors["dimensions"]})
    monkeypatch.setattr(llm, "propose", lambda anchors, entity, evidence, dims=None, feedback=None: {
        "dimensions": {d: {"score": 1, "confidence": "high", "summary": "s", "sources": ["EV-1"]}
                       for d in dims},
        "attempts": 1, "model": "producer", "prompt_hash": "h", "usage": {}, "cost_usd": 0.01,
        "evidence_ids": ["EV-1"]})
    queue = list(replies)
    monkeypatch.setattr(llm, "validate_proposal", lambda anchors, entity, evidence, dims:
                        {"checks": queue.pop(0), "usage": {}, "cost_usd": 0.01, "model": "watson"})

    spec = runner.create_spec({"legal_name": "T"}, [{"title": "Doc", "body": "x", "kind": "x"}])
    job = runner.create_job(spec["id"], mode="live")
    runner.step(job["id"]); runner.step(job["id"]); result = runner.step(job["id"])
    return spec, job, result


_OK = {"verdict": "confirmed", "reason": "supported"}
_NO = {"verdict": "unsupported", "reason": "over-reached"}


@pytest.mark.parametrize("reply", [
    {},                                                     # no checks at all
    {"financial_stability": _OK},                           # one dimension omitted
    {"financial_stability": _OK, "operational_resilience": None},
    {"financial_stability": _OK, "operational_resilience": "confirmed"},  # wrong shape
    [],                                                     # checks is not an object
])
def test_a_dimension_watson_does_not_answer_for_is_not_published(monkeypatch, reply):
    spec, job, result = _run_validate(monkeypatch, reply, {})

    assert spec["dimensions"]["operational_resilience"]["score"] is None
    assert spec["dimensions"]["operational_resilience"]["validator_verdict"] == "insufficient"
    assert "operational_resilience" in job["validation"]["downgraded"]
    assert "operational_resilience" not in job["validation"]["upheld"]
    assert result["event"]["ok"] is False


def test_a_second_pass_refusal_withdraws_an_earlier_confirmation(monkeypatch):
    spec, job, _ = _run_validate(
        monkeypatch,
        {"financial_stability": _OK, "operational_resilience": _NO},
        {"financial_stability": _NO, "operational_resilience": _OK},
    )

    assert spec["dimensions"]["financial_stability"]["score"] is None
    assert job["validation"]["upheld"] == ["operational_resilience"]
    assert job["validation"]["downgraded"] == ["financial_stability"]


@pytest.mark.parametrize("sources, has_median, refused", [
    (["A"], False, True),
    (["A"], True, True),
    (["A", "M"], True, False),
])
def test_anchor_two_needs_cited_sector_median_evidence(sources, has_median, refused):
    from app import llm
    docs = [{"id": "A", "kind": "audited_accounts"}]
    if has_median:
        docs.append({"id": "M", "kind": "sector_median"})
    cov = {"financial_stability": llm.qualifying(
        {"dimensions": {"financial_stability": {"requires": ["audited_accounts"]}}},
        docs, "financial_stability")}
    proposed = {"financial_stability": {"score": 2, "sources": sources}}
    assert bool(llm._unevidenced_anchors(proposed, cov)) is refused


def test_sector_median_alone_does_not_cover_the_dimension():
    from app import llm
    anchors = {"dimensions": {"financial_stability": {"requires": ["audited_accounts"]}}}
    docs = [{"id": "M", "kind": "sector_median"}]
    assert llm.qualifying(anchors, docs, "financial_stability") == []
