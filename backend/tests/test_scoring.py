"""Tests for the deterministic scorer.

These are the regression anchors for the demo. If a change moves CP-0001 or
CP-0002 outside tolerance, the gate fails and the demo says so on its own
Controls page — which is the point of having anchors at all.
"""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.scoring import (  # noqa: E402
    ANCHOR_VERSION,
    MECHANICAL_PROCEDURES,
    MIN_COVERAGE,
    assess,
    publish_score,
    score_dimension,
)

ANCHORS = json.loads((ROOT / "data" / "anchors.json").read_text())
RECORDS = {p.stem: json.loads(p.read_text()) for p in (ROOT / "data" / "counterparties").glob("*.json")}

# Locked expectations. Tolerance is ±0.3, the same band the published brief uses.
GOLDEN = {"CP-0001": (9.79, "LOW_RISK"), "CP-0002": (7.50, "MODERATE_RISK")}
TOLERANCE = 0.3


def test_anchor_mapping_is_fixed_arithmetic():
    assert score_dimension("financial_stability", {"score": 2, "sources": ["EV-1001"]}, ANCHORS)["scaled"] == 10.0
    assert score_dimension("financial_stability", {"score": 0, "sources": ["EV-1001"]}, ANCHORS)["scaled"] == 5.0
    assert score_dimension("financial_stability", {"score": -2, "sources": ["EV-1001"]}, ANCHORS)["scaled"] == 0.0


def test_score_without_sources_is_refused():
    """The evidence-sufficiency rule: no source, no number."""
    out = score_dimension("financial_stability", {"score": 2, "sources": []}, ANCHORS)
    assert out["score"] is None
    assert out["evidence_ok"] is False
    assert "no_source_cited" in out["applied_rule"]


def test_score_flagged_no_evidence_is_refused():
    out = score_dimension("operational_resilience", {"score": 1, "sources": ["EV-1008"], "no_evidence": True}, ANCHORS)
    assert out["score"] is None
    assert "insufficient_evidence" in out["applied_rule"]


def test_applied_rule_is_reconstructable():
    out = score_dimension("sanctions_adverse_media", {"score": 2, "sources": ["EV-1003", "EV-1004"]}, ANCHORS)
    rule = out["applied_rule"]
    assert rule.startswith(ANCHOR_VERSION)
    assert "dimension=sanctions_adverse_media" in rule
    assert "anchor=2" in rule
    assert "weight=4" in rule
    assert out["weight"] == 4 and out["anchor_text"]


@pytest.mark.parametrize("cid,expected_score,expected_verdict", [
    ("CP-0001", *GOLDEN["CP-0001"]),
    ("CP-0002", *GOLDEN["CP-0002"]),
])
def test_golden_anchors_hold(cid, expected_score, expected_verdict):
    out = assess(RECORDS[cid], ANCHORS)
    assert abs(out["overall_score"] - expected_score) <= TOLERANCE, out["overall_score"]
    assert out["verdict"] == expected_verdict


def test_verified_disqualifier_overrides_a_good_score():
    """CP-0005 scores 5.0 but carries a verified shell-ownership finding."""
    out = assess(RECORDS["CP-0005"], ANCHORS)
    assert out["verdict"] == "REJECTED"
    assert "categorical_override" in out["applied_rule"]
    assert out["overall_score"] == pytest.approx(5.0, abs=0.01)


def test_unverified_disqualifier_cannot_produce_a_reject():
    """The fail-closed gate. CP-0004 has a confirmed sanctions match and no verifier."""
    out = assess(RECORDS["CP-0004"], ANCHORS)
    assert out["verdict"] == "PENDING_VERIFICATION"
    assert out["verdict"] != "REJECTED"
    assert "fail_closed_gate" in out["applied_rule"]


def test_unverified_disqualifier_stays_pending_even_at_low_score():
    record = json.loads(json.dumps(RECORDS["CP-0004"]))
    for d in record["dimensions"].values():
        d["score"] = -2
    out = assess(record, ANCHORS)
    assert out["verdict"] == "PENDING_VERIFICATION"


def test_low_coverage_is_indeterminate_not_zero():
    """CP-0010 has evidence for barely two dimensions; that is not a low score."""
    out = assess(RECORDS["CP-0010"], ANCHORS)
    assert out["verdict"] == "INDETERMINATE"
    assert out["coverage"] < MIN_COVERAGE


def test_coverage_is_weight_based_not_count_based():
    out = assess(RECORDS["CP-0005"], ANCHORS)
    # three of five dimensions carry evidence, but sanctions (w4) + financial (w3) dominate
    assert out["assessed_weight"] == 9 and out["total_weight"] == 12


def test_no_record_is_published_without_a_rule():
    for cid, rec in RECORDS.items():
        out = assess(rec, ANCHORS)
        assert out["applied_rule"], cid
        for d in out["dimensions"]:
            assert d["applied_rule"], (cid, d["dimension"])


def test_review_state_reflects_attestations():
    assert assess(RECORDS["CP-0001"], ANCHORS)["review_state"] == "attested"
    assert assess(RECORDS["CP-0010"], ANCHORS)["review_state"] == "unreviewed"
    assert assess(RECORDS["CP-0002"], ANCHORS)["review_state"] == "partial"


def test_every_fixture_kind_is_in_the_canonical_vocabulary():
    """The two-vocabularies trap: a fixture kind outside the rubric's ``requires``
    would match zero coverage in live mode. Assert one vocabulary, end to end."""
    from app import disqualifiers

    requires = {c for dim in ANCHORS["dimensions"].values() for c in dim.get("requires", [])}
    non_scoring = {"registry_extract", "unclassified"}
    # A disqualifier-only class (court_or_regulator_record) is part of the vocabulary even
    # though no dimension scores against it — the alternative is a rule with no admissible class.
    vocabulary = requires | non_scoring | disqualifiers.OFFICIAL_CLASSES
    for p in (ROOT / "data" / "evidence").glob("*.json"):
        doc = json.loads(p.read_text())
        assert doc["kind"] in vocabulary, (p.stem, doc["kind"])


def test_rounding_cannot_promote_a_score_across_a_band_floor():
    """Insurance for ARCHITECTURE §11: a new dimension makes these values reachable."""
    assert publish_score(7.996) == 7.99          # rounded 8.00 would have published LOW_RISK
    assert publish_score(2.4999) == 2.49         # rounded 2.50 would have published ENHANCED
    assert publish_score(8.0) == 8.0             # an exact floor is not dragged down


def test_mechanical_dimension_computes_the_anchor_in_code():
    out = score_dimension("data_protection", {
        "facts": {"independent_attestation_current": True,
                  "surveillance_audit_passed_current_cycle": True},
        "sources": ["EV-1005"]}, ANCHORS)
    assert out["score"] == 2 and out["scaled"] == 10.0
    assert "rule=mechanical" in out["applied_rule"]
    assert out["mechanical"]["why"] == "attested_and_audited"


def test_a_recorded_anchor_cannot_override_the_procedure():
    """The claim: on this dimension the model does not get the last word on the digit."""
    out = score_dimension("data_protection", {
        "score": -2,
        "facts": {"independent_attestation_current": True,
                  "surveillance_audit_passed_current_cycle": True},
        "sources": ["EV-1005"]}, ANCHORS)
    assert out["score"] == 2
    assert out["mechanical"]["recorded_anchor"] == -2


def test_mechanical_dimension_refuses_when_the_facts_do_not_reach_an_anchor():
    out = score_dimension("data_protection", {"facts": {}, "sources": ["EV-1005"]}, ANCHORS)
    assert out["score"] is None and out["evidence_ok"] is False
    assert "carried=null" in out["applied_rule"]


def test_mechanical_dimension_still_requires_a_source():
    out = score_dimension("data_protection",
                          {"facts": {"independent_attestation_current": True}}, ANCHORS)
    assert out["score"] is None and "no_source_cited" in out["applied_rule"]


def test_every_mechanical_dimension_names_a_known_procedure():
    for dim, meta in ANCHORS["dimensions"].items():
        if meta.get("mechanical"):
            assert meta["mechanical"]["procedure"] in MECHANICAL_PROCEDURES, dim
            assert meta["mechanical"]["facts"], dim


def test_fixture_facts_reproduce_every_recorded_anchor():
    """Migration proof: the procedure agrees with every anchor the corpus already carried."""
    for cid, rec in RECORDS.items():
        for dim, dd in rec["dimensions"].items():
            if not ANCHORS["dimensions"][dim].get("mechanical") or not dd.get("sources"):
                continue
            assert score_dimension(dim, dd, ANCHORS)["score"] == dd["score"], (cid, dim)


def test_every_disqualifier_in_the_corpus_is_admissible_under_c7():
    from app import disqualifiers

    evidence = {p.stem: json.loads(p.read_text())
                for p in (ROOT / "data" / "evidence").glob("*.json")}
    checked = 0
    for cid, rec in RECORDS.items():
        for candidate in rec.get("disqualifier_candidates", []):
            assert disqualifiers.validate_candidate(candidate, evidence) == [], cid
            checked += 1
    assert checked >= 3  # the corpus exercises verified and unverified findings


def test_every_citation_matches_its_dimensions_vocabulary():
    """A document cited for a dimension must carry a class that dimension accepts —
    the sibling trap to the two-vocabularies bug, where a doc is cited for a
    dimension it cannot satisfy."""
    evidence = {p.stem: json.loads(p.read_text())
                for p in (ROOT / "data" / "evidence").glob("*.json")}
    for cid, rec in RECORDS.items():
        for dim, dd in rec["dimensions"].items():
            required = set(ANCHORS["dimensions"][dim].get("requires") or [])
            for eid in dd.get("sources", []):
                assert evidence[eid]["kind"] in required, (cid, dim, eid, evidence[eid]["kind"])
