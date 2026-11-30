"""Run engine — the operator surface behind /admin.

A job takes a specification and advances through six stages, one call at a time, so
the UI can render the pipeline as it happens without holding a request open.

The stages are deterministic. There is no model here: the "propose" stage applies the
anchors recorded in the specification, exactly as a replay of a recorded run would.
What the demo is showing is the *shape* of the pipeline and where the controls sit,
not a live inference.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import store
from .scoring import ANCHOR_VERSION, assess, load_anchors

BASE = Path(__file__).resolve().parents[2]
ANCHORS = load_anchors(BASE / "data" / "anchors.json")

STAGES = ("research", "propose", "compute", "validate", "review", "publish")

STAGE_LABELS = {
    "research": "Research — gather documents and record their provenance",
    "propose": "Propose — choose an anchor per dimension, cite sources",
    "compute": "Compute — code turns anchors into the score and verdict",
    "validate": "Validate — look for a summary that contradicts its own anchor",
    "review": "Review — route to a human queue; attestations recorded per field",
    "publish": "Publish — record becomes visible with its rule and trace attached",
}

SPECS: list[dict] = json.loads((BASE / "data" / "specs.json").read_text())
JOBS: dict[str, dict] = {}


# ── specifications ───────────────────────────────────────────────────────────
def spec(spec_id: str) -> dict | None:
    return next((s for s in SPECS if s["id"] == spec_id), None)


def _next_id() -> str:
    ids = [cid for cid in store.all_records() if cid.startswith("CP-")]
    nums = [int(c.split("-")[1]) for c in ids if c.split("-")[1].isdigit()]
    return f"CP-{(max(nums) + 1):04d}" if nums else "CP-0001"


# ── jobs ─────────────────────────────────────────────────────────────────────
def create_job(spec_id: str, actor: str = "operator") -> dict:
    s = spec(spec_id)
    if not s:
        raise KeyError(spec_id)
    job = {
        "id": f"JOB-{uuid.uuid4().hex[:8]}",
        "spec_id": spec_id,
        "legal_name": s["legal_name"],
        "actor": actor,
        "stage_index": 0,
        "status": "queued",
        "events": [],
        "record_id": None,
        "verdict": None,
        "score": None,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    JOBS[job["id"]] = job
    return job


def _event(job: dict, stage: str, detail: str, ok: bool = True, **extra) -> dict:
    ev = {
        "stage": stage,
        "label": STAGE_LABELS[stage],
        "detail": detail,
        "ok": ok,
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        **extra,
    }
    job["events"].append(ev)
    return ev


def step(job_id: str) -> dict:
    """Advance one stage. Returns the event, plus job state."""
    job = JOBS.get(job_id)
    if not job:
        raise KeyError(job_id)
    if job["status"] in ("complete", "failed"):
        return {"job": job, "event": None, "done": True}

    stage = STAGES[job["stage_index"]]
    s = spec(job["spec_id"])

    if stage == "research":
        cited = sorted({e for d in s["dimensions"].values() for e in d.get("sources", [])})
        missing = [k for k, d in s["dimensions"].items() if not d.get("sources")]
        detail = (f"{len(cited)} documents retrieved and referenced · "
                  f"{len(missing)} dimension(s) returned no source")
        ev = _event(job, stage, detail, ok=not missing, sources=cited)

    elif stage == "propose":
        # Count refusals exactly as the scorer will, not by whether a number is
        # present — a dimension marked no-evidence or carrying no source is refused
        # downstream even when a provisional anchor was recorded.
        refused = [
            k for k, d in s["dimensions"].items()
            if d.get("score") is None or d.get("no_evidence") or not d.get("sources")
        ]
        proposed = len(s["dimensions"]) - len(refused)
        detail = (f"{proposed} anchor(s) proposed against {ANCHOR_VERSION} · "
                  f"{len(refused)} refused for lack of evidence")
        ev = _event(job, stage, detail, ok=not refused,
                    anchors={k: d.get("score") for k, d in s["dimensions"].items()})

    elif stage == "compute":
        a = assess(_to_record(job, s), ANCHORS)
        job["score"] = a["overall_score"]
        job["verdict"] = a["verdict"]
        detail = (f"score {a['overall_score'] if a['overall_score'] is not None else '—'} · "
                  f"coverage {a['coverage']:.0%} · verdict {a['verdict']} · "
                  f"rule {a['applied_rule']}")
        ev = _event(job, stage, detail, rule=a["applied_rule"])

    elif stage == "validate":
        flags = _validate(s)
        detail = (f"{len(flags)} contradiction(s) raised — triage signal, not a gate"
                  if flags else "no known contradiction pattern matched")
        ev = _event(job, stage, detail, ok=not flags, flags=flags)

    elif stage == "review":
        pending = [k for k in s["dimensions"]]
        detail = (f"routed {len(pending)} field(s) to the review queue · "
                  f"a disqualifier, if any, cannot take effect without a named verifier")
        ev = _event(job, stage, detail, pending=pending)

    elif stage == "publish":
        rec = _to_record(job, s)
        store.add(rec)
        job["record_id"] = rec["id"]
        a = assess(rec, ANCHORS)
        detail = f"published as {rec['id']} · {a['verdict']}"
        ev = _event(job, stage, detail, record_id=rec["id"])

    else:  # pragma: no cover
        ev = _event(job, stage, "unknown stage", ok=False)

    job["stage_index"] += 1
    if job["stage_index"] >= len(STAGES):
        job["status"] = "complete"
    else:
        job["status"] = "running"
    return {"job": job, "event": ev, "done": job["status"] == "complete"}


def _validate(spec_dict: dict) -> list[dict]:
    """Deterministic contradiction checks — a replay of the recorded validator.

    These mirror the real patterns: a score with no source, a score marked
    no-evidence, and an unverified disqualifier. They are shown as triage signals.
    """
    flags = []
    for dim, d in spec_dict["dimensions"].items():
        if d.get("score") is not None and not d.get("sources"):
            flags.append({"type": "no_source_cited", "confidence": "high", "dimension": dim,
                          "rationale": "A score is recorded with no supporting source."})
        if d.get("no_evidence") and d.get("score") is not None:
            flags.append({"type": "evidence_insufficiency", "confidence": "high", "dimension": dim,
                          "rationale": "Marked as having no evidence, yet carries a numeric score."})
    for c in spec_dict.get("disqualifier_candidates", []):
        if not c.get("verified_by"):
            flags.append({"type": "disqualifier_unverified", "confidence": "high",
                          "dimension": "sanctions_adverse_media",
                          "rationale": f"Candidate '{c['class']}' has no named verifier; it cannot take effect."})
    return flags


def _to_record(job: dict, s: dict) -> dict:
    rid = job.get("record_id") or _next_id()
    return {
        "id": rid,
        "legal_name": s["legal_name"],
        "jurisdiction": s["jurisdiction"],
        "registration": s["registration"],
        "sector": s["sector"],
        "onboarded": datetime.now(timezone.utc).date().isoformat(),
        "tier": s.get("tier", "T2_STANDARD"),
        "dimensions": s["dimensions"],
        "validator_flags": _validate(s),
        "disqualifier_candidates": s.get("disqualifier_candidates", []),
        "review": {k: {"state": "pending_review", "by": None, "at": None} for k in s["dimensions"]},
        "trace": {
            "run_id": f"RUN-{job['id']}",
            "trace_id": uuid.uuid4().hex,
            "model": "replay",
            "prompt_version": "policy_v7",
            "cost_usd": 0.0,
            "started_at": job["created_at"],
        },
        "corrections": [],
    }


def reset() -> None:
    JOBS.clear()
    store.reset()
