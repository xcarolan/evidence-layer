"""Deterministic scoring.

The model supplies evidence, confidence and a proposed anchor per dimension. This
module decides the numbers. Nothing here calls a model, and nothing here reads
anything the model wrote except the anchor value and its sources.

Every published figure carries an `applied_rule` string naming the anchor set, the
dimension, the anchor applied and the weight. That string is the audit trail: a
reviewer can reconstruct the score from it without trusting this code.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

# Read from the rubric itself. A hardcoded constant silently went stale when the anchors
# were revised, so every applied_rule string cited a version that no longer matched the file.
RUBRIC_PATH = Path(__file__).resolve().parents[2] / "data" / "anchors.json"
ANCHOR_VERSION = json.loads(RUBRIC_PATH.read_text()).get("version", "anchor-unknown")


def rubric_fingerprint(path: Path | None = None) -> str:
    """sha256 of the rubric *bytes*, not of a parsed view.

    The gate compares this against a recorded baseline: a rubric edit nobody re-baselined
    is a scoring change, and a scoring change must not reach a published number silently.
    Hashing the file rather than the dict means a comment or whitespace edit also counts —
    deliberate, because the rubric is data and its exact text is the thing being trusted.
    """
    return hashlib.sha256(Path(path or RUBRIC_PATH).read_bytes()).hexdigest()

# A dimension contributes to the overall only if it carries evidence. Below this
# share of the total weight the record is INDETERMINATE rather than scored on a
# fragment of its dimensions.
MIN_COVERAGE = 0.60

VERDICT_BANDS = [
    (8.0, "LOW_RISK"),
    (5.0, "MODERATE_RISK"),
    (2.5, "ENHANCED_DUE_DILIGENCE"),
    (0.0, "HIGH_RISK"),
]


def _band_for(score: float) -> str:
    """The published band for a score. Bands are floors, not ranges."""
    return next(v for threshold, v in VERDICT_BANDS if score >= threshold)


def publish_score(raw: float, ndigits: int = 2) -> float:
    """Round a score to its published precision without letting rounding cross a band floor.

    The bad case is narrow but real once the rubric grows: a weighted mean of 7.996 is
    MODERATE, rounds to 8.00, and mere comparison against the floor publishes LOW_RISK.
    With the current five dimensions and weights 3/4/2/2/1 the reachable grid never lands
    in a floor's last 0.005 — this is NOT a live defect being fixed. But ARCHITECTURE §11
    says a new dimension appears automatically, and that is exactly the change that makes
    it reachable, so the guard is insurance and the comment says so.

    Rounding can only cross a floor upward, and the floors are themselves 2-decimal values,
    so truncating back to the band the unrounded score belongs to always lands correctly.
    """
    precise = round(float(raw), 6)
    rounded = round(precise, ndigits)
    if _band_for(rounded) != _band_for(precise):
        factor = 10**ndigits
        rounded = math.floor(precise * factor) / factor
    return rounded

# Plain-language meanings, used by the UI so the demo explains itself.
# (band, what it means, what to do)
VERDICT_MEANINGS = {
    "LOW_RISK": ("8.0 – 10", "Assessed low risk on the evidence available.", "Standard monitoring."),
    "MODERATE_RISK": ("5.0 – 7.9", "Acceptable, with weaknesses that need watching.",
                      "Onboard with periodic review."),
    "ENHANCED_DUE_DILIGENCE": ("2.5 – 4.9", "Material weaknesses in the record.",
                               "Remediate or apply enhanced monitoring before onboarding."),
    "HIGH_RISK": ("0 – 2.4", "Serious weaknesses across the assessed dimensions.",
                  "Do not onboard without escalation."),
    "REJECTED": ("override", "A disqualifying finding that a named human has verified.",
                 "Decline. The verdict applies regardless of the score."),
    "PENDING_VERIFICATION": ("override", "A disqualifying finding was raised but no named human has "
                                         "verified it. It has NOT been treated as a rejection.",
                             "Escalate to a named reviewer. The record cannot be declined on an "
                             "automated finding."),
    "INDETERMINATE": ("override", "Too little of the record carries evidence to score it responsibly. "
                                  "No number is published.",
                      "Obtain the missing evidence, then re-assess."),
    "SUSPENDED": ("withheld", "Publication is suspended by the operator. Stored data and the pipeline "
                              "are untouched; only the served output is withdrawn.",
                  "Resolve the reason for suspension, then re-enable publication."),
}


def load_anchors(path: Path) -> dict:
    """Load the rubric from disk."""
    return json.loads(Path(path).read_text())


def _anchor_to_10(score: int) -> float:
    """Map an anchor value in [-2, +2] onto [0, 10].

    Fixed arithmetic, not a model call: -2 -> 0.0, 0 -> 5.0, +2 -> 10.0.
    """
    return (score + 2) / 4 * 10


# ── Mechanical dimensions ────────────────────────────────────────────────────
# A mechanical dimension is not anchored by the model. The model — or the fixture author —
# supplies affirmative facts; code applies the decision procedure and produces the anchor.
# It is the same split the production system settled on for campaign finance and documented
# coverage: extraction is a model job, arithmetic is not.
#
# Facts are affirmative-only. A fact that is absent or null is UNKNOWN, never "clean".
# A procedure that cannot reach a documented anchor returns None and the dimension is
# refused rather than scored: the rubric's own gap is not a licence to invent a number.
#
# First matching rule wins, and each returns a token naming the fact that fired, so the
# applied_rule string stays reconstructable without trusting this code.


def data_protection_v1(facts: dict) -> tuple[int | None, str]:
    """data_protection: attestation currency and breach state → anchor.

    Operationalises the five anchors in anchors.json. ``surveillance_audit_passed`` is the
    fact separating "current attestation" (1) from "current attestation plus an independent
    test result in the cycle" (2); the rubric says incident-response test, and this procedure
    accepts an independent audit or test as the same class of evidence.
    """
    undisclosed = facts.get("breach_undisclosed")
    disclosed = facts.get("breach_disclosed")
    remediated = facts.get("remediation_complete")
    open_high = facts.get("open_high_severity_findings")
    attested = facts.get("independent_attestation_current")
    audited = facts.get("surveillance_audit_passed_current_cycle")

    if undisclosed is True:
        return -2, "breach_undisclosed"
    if disclosed is True and open_high is True:
        return -2, "breach_disclosed_with_open_high_findings"
    if disclosed is True and remediated is False:
        return -1, "breach_disclosed_unremediated"
    if attested is False:
        return 0, "no_independent_attestation"
    if attested is True and audited is True:
        return 2, "attested_and_audited"
    if attested is True:
        return 1, "attested_no_audit_in_cycle"
    return None, "attestation_state_unknown"


MECHANICAL_PROCEDURES = {
    "data_protection_v1": data_protection_v1,
}


def score_dimension(dimension: str, spec: dict, anchors: dict) -> dict:
    """Score one dimension, or decline to.

    The evidence-sufficiency rule lives here: a dimension with no anchor value, or
    with no source at all, produces `score: None` and an applied_rule that says so.
    A model cannot get a number published without naming a source.
    """
    weight = anchors["dimensions"][dimension]["weight"]
    value = spec.get("score")
    sources = spec.get("sources") or []

    if spec.get("no_evidence"):
        return {
            "dimension": dimension,
            "label": anchors["dimensions"][dimension]["label"],
            "score": None,
            "weight": weight,
            "scaled": None,
            "sources": sources,
            "applied_rule": f"{ANCHOR_VERSION}:dimension={dimension};rule=insufficient_evidence;weight={weight}",
            "evidence_ok": False,
            "confidence": spec.get("confidence", "low"),
            "summary": spec.get("summary", ""),
        }

    if not sources:
        return {
            "dimension": dimension,
            "label": anchors["dimensions"][dimension]["label"],
            "score": None,
            "weight": weight,
            "scaled": None,
            "sources": [],
            "applied_rule": f"{ANCHOR_VERSION}:dimension={dimension};rule=no_source_cited;weight={weight}",
            "evidence_ok": False,
            "confidence": spec.get("confidence", "low"),
            "summary": spec.get("summary", ""),
        }

    mechanical = anchors["dimensions"][dimension].get("mechanical")
    if mechanical:
        procedure = mechanical["procedure"]
        computed, why = MECHANICAL_PROCEDURES[procedure](spec.get("facts") or {})
        if computed is None:
            return {
                "dimension": dimension,
                "label": anchors["dimensions"][dimension]["label"],
                "score": None,
                "weight": weight,
                "scaled": None,
                "sources": sources,
                "applied_rule": (
                    f"{ANCHOR_VERSION}:dimension={dimension};rule=mechanical;"
                    f"procedure={procedure};carried=null;why={why};weight={weight}"
                ),
                "evidence_ok": False,
                "confidence": spec.get("confidence", "low"),
                "summary": spec.get("summary", ""),
                "mechanical": {"procedure": procedure, "carried": None, "why": why,
                               "facts": spec.get("facts") or {}},
            }
        out = {
            "dimension": dimension,
            "label": anchors["dimensions"][dimension]["label"],
            "score": computed,
            "weight": weight,
            "scaled": _anchor_to_10(computed),
            "anchor_text": anchors["dimensions"][dimension]["anchors"][str(computed)],
            "sources": sources,
            "applied_rule": (
                f"{ANCHOR_VERSION}:dimension={dimension};rule=mechanical;"
                f"procedure={procedure};anchor={computed};why={why};"
                f"weight={weight};evidence={len(sources)}"
            ),
            "evidence_ok": True,
            "confidence": "high",
            "summary": spec.get("summary", ""),
            "mechanical": {"procedure": procedure, "carried": computed, "why": why,
                           "facts": spec.get("facts") or {}},
        }
        if spec.get("score") is not None and int(spec["score"]) != computed:
            # The producer's digit is kept for the audit trail, never for the score —
            # the same posture the validator takes with ``producer_score``.
            out["mechanical"]["recorded_anchor"] = int(spec["score"])
        return out

    if value is None:
        return {
            "dimension": dimension,
            "label": anchors["dimensions"][dimension]["label"],
            "score": None,
            "weight": weight,
            "scaled": None,
            "sources": sources,
            "applied_rule": f"{ANCHOR_VERSION}:dimension={dimension};rule=insufficient_evidence;weight={weight}",
            "evidence_ok": False,
            "confidence": spec.get("confidence", "low"),
            "summary": spec.get("summary", ""),
        }

    return {
        "dimension": dimension,
        "label": anchors["dimensions"][dimension]["label"],
        "score": int(value),
        "weight": weight,
        "scaled": _anchor_to_10(int(value)),
        "anchor_text": anchors["dimensions"][dimension]["anchors"][str(int(value))],
        "sources": sources,
        "applied_rule": (
            f"{ANCHOR_VERSION}:dimension={dimension};anchor={int(value)};"
            f"weight={weight};evidence={len(sources)}"
        ),
        "evidence_ok": True,
        "confidence": spec.get("confidence", "low"),
        "summary": spec.get("summary", ""),
    }


def assess(record: dict, anchors: dict) -> dict:
    """Full deterministic assessment: dimensions, coverage, score, verdict.

    Verdict precedence, and the order matters:

      1. a VERIFIED disqualifier  -> REJECTED, whatever the number says
      2. an UNVERIFIED disqualifier -> PENDING_VERIFICATION, never REJECTED
      3. coverage below MIN_COVERAGE -> INDETERMINATE
      4. otherwise the score band

    Rule 2 is the fail-closed gate: an automated finding cannot produce an adverse
    verdict on its own.
    """
    dims = [score_dimension(d, record["dimensions"].get(d, {}), anchors)
            for d in anchors["dimensions"]]

    total_weight = sum(d["weight"] for d in dims)
    assessed = [d for d in dims if d["evidence_ok"]]
    assessed_weight = sum(d["weight"] for d in assessed)
    coverage = assessed_weight / total_weight if total_weight else 0.0

    overall = None
    if assessed_weight:
        weighted = sum(d["scaled"] * d["weight"] for d in assessed)
        overall = publish_score(weighted / assessed_weight)

    verified = [c for c in record.get("disqualifier_candidates", [])
                if c.get("verified_by")]
    unverified = [c for c in record.get("disqualifier_candidates", [])
                  if not c.get("verified_by")]

    if verified:
        verdict, reason = "REJECTED", f"verified disqualifier: {verified[0]['class']}"
        applied_rule = f"{ANCHOR_VERSION}:verdict=rejected;rule=categorical_override;verified={verified[0]['verified_by']}"
    elif unverified:
        verdict, reason = "PENDING_VERIFICATION", f"unverified disqualifier candidate: {unverified[0]['class']}"
        applied_rule = f"{ANCHOR_VERSION}:verdict=pending_verification;rule=fail_closed_gate"
    elif coverage < MIN_COVERAGE:
        verdict, reason = "INDETERMINATE", f"coverage {coverage:.0%} below {MIN_COVERAGE:.0%} minimum"
        applied_rule = f"{ANCHOR_VERSION}:verdict=indeterminate;rule=insufficient_coverage;coverage={coverage:.2f}"
        # Refuse to publish a number we will not stand behind. The partial figure is
        # not withheld as a display trick: it is absent from the payload entirely.
        overall = None
    else:
        verdict = _band_for(overall)
        reason = f"score band at {overall}"
        applied_rule = f"{ANCHOR_VERSION}:verdict={verdict.lower()};rule=score_band;score={overall}"

    review = record.get("review", {})
    reviewed = [k for k, v in review.items() if v.get("state") == "human_reviewed"]

    return {
        "counterparty": record["id"],
        "legal_name": record["legal_name"],
        "jurisdiction": record["jurisdiction"],
        "sector": record["sector"],
        "tier": record.get("tier"),
        "dimensions": dims,
        "overall_score": overall,
        "coverage": round(coverage, 3),
        "assessed_weight": assessed_weight,
        "total_weight": total_weight,
        "verdict": verdict,
        "verdict_reason": reason,
        "applied_rule": applied_rule,
        "disqualifiers": record.get("disqualifier_candidates", []),
        "flags": record.get("validator_flags", []),
        "reviewed_dimensions": reviewed,
        "review_state": (
            "attested" if len(reviewed) == len(dims) else
            "partial" if reviewed else "unreviewed"
        ),
    }
