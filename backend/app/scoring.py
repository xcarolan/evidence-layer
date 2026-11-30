"""Deterministic scoring.

The model supplies evidence, confidence and a proposed anchor per dimension. This
module decides the numbers. Nothing here calls a model, and nothing here reads
anything the model wrote except the anchor value and its sources.

Every published figure carries an `applied_rule` string naming the anchor set, the
dimension, the anchor applied and the weight. That string is the audit trail: a
reviewer can reconstruct the score from it without trusting this code.
"""

from __future__ import annotations

import json
from pathlib import Path

# Read from the rubric itself. A hardcoded constant silently went stale when the anchors
# were revised, so every applied_rule string cited a version that no longer matched the file.
ANCHOR_VERSION = json.loads(
    (Path(__file__).resolve().parents[2] / "data" / "anchors.json").read_text()
).get("version", "anchor-unknown")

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
}


def load_anchors(path: Path) -> dict:
    """Load the rubric from disk."""
    return json.loads(Path(path).read_text())


def _anchor_to_10(score: int) -> float:
    """Map an anchor value in [-2, +2] onto [0, 10].

    Fixed arithmetic, not a model call: -2 -> 0.0, 0 -> 5.0, +2 -> 10.0.
    """
    return (score + 2) / 4 * 10


def score_dimension(dimension: str, spec: dict, anchors: dict) -> dict:
    """Score one dimension, or decline to.

    The evidence-sufficiency rule lives here: a dimension with no anchor value, or
    with no source at all, produces `score: None` and an applied_rule that says so.
    A model cannot get a number published without naming a source.
    """
    weight = anchors["dimensions"][dimension]["weight"]
    value = spec.get("score")
    sources = spec.get("sources") or []

    if value is None or spec.get("no_evidence"):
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
        overall = round(weighted / assessed_weight, 2)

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
        verdict = next(v for threshold, v in VERDICT_BANDS if overall >= threshold)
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
