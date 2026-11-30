"""The run gate — what a run is allowed to execute under.

Two things can move a published number without anyone reviewing a change: the rubric file
and the code that reads it. The rubric is hashed and checked against a recorded baseline, so
an edit to ``data/anchors.json`` is an event somebody signs for — the same act as
re-baselining the golden anchors — rather than a side effect that quietly changes every
subsequent score.

This is the demo's equivalent of a config-fingerprint gate. The prompt version is recorded
per run instead of gated: prompts move constantly during development, and the trace already
pins each record to the prompt that produced it.
"""

from __future__ import annotations

import json
from pathlib import Path

from datetime import datetime, timezone

from . import llm, store
from .scoring import ANCHOR_VERSION, assess, load_anchors, rubric_fingerprint

BASE = Path(__file__).resolve().parents[2]
BASELINE_PATH = BASE / "data" / "gate_baseline.json"

# Locked expectations. Tolerance is ±0.3, the same band the published brief uses. Changing a
# number here is re-baselining, and it is a commit somebody reviews.
GOLDEN = {"CP-0001": (9.79, 0.3), "CP-0002": (7.50, 0.3)}
ANCHORS = load_anchors(BASE / "data" / "anchors.json")


class RubricDrift(RuntimeError):
    """The rubric on disk is not the rubric the current anchors were established against."""


def baseline() -> dict:
    """The recorded baseline, or an empty dict when nobody has baselined yet."""
    try:
        data = json.loads(BASELINE_PATH.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def config() -> dict:
    """Everything a record's provenance needs to name the run it was produced under."""
    return {
        "rubric_sha": rubric_fingerprint(),
        "anchor_version": ANCHOR_VERSION,
        "prompt_version": llm.prompt_version(),
        "validator_prompt_version": llm.validator_prompt_version(),
        "model": llm.DEFAULT_MODEL,
    }


def status() -> dict:
    """Whether this process may start a run, and what differs if not."""
    b = baseline()
    cfg = config()
    drift = []
    if not b.get("rubric_sha"):
        drift.append("no recorded baseline")
    elif b["rubric_sha"] != cfg["rubric_sha"]:
        drift.append("rubric_sha")
    return {"config": cfg, "baseline": b, "drift": drift, "passed": not drift}


def require_baseline() -> dict:
    """Raise RubricDrift unless the rubric matches the baseline. Fail closed."""
    s = status()
    if s["drift"]:
        raise RubricDrift(
            "rubric fingerprint does not match the recorded baseline ("
            f"{s['config']['rubric_sha'][:12]} vs {str(s['baseline'].get('rubric_sha'))[:12]}); "
            "re-baseline deliberately before starting a run"
        )
    return s


def result() -> dict:
    """The regression gate: locked anchors inside tolerance, under a baselined rubric.

    Lives here rather than in the HTTP layer so the same function backs the page, the API and
    ``scripts/gate.py`` — a gate nobody can run from a terminal is a gate nobody runs.
    """
    records = store.all_records()
    rows, passed = [], True
    for cid, (expected, tolerance) in GOLDEN.items():
        rec = records.get(cid)
        a = assess(rec, ANCHORS) if rec else {"overall_score": None, "verdict": None,
                                             "legal_name": cid}
        ok = a["overall_score"] is not None and abs(a["overall_score"] - expected) <= tolerance
        passed = passed and ok
        rows.append(
            {
                "counterparty": cid,
                "legal_name": a["legal_name"],
                "expected": expected,
                "tolerance": tolerance,
                "actual": a["overall_score"],
                "verdict": a["verdict"],
                "passed": ok,
            }
        )
    status_ = status()
    return {
        "passed": passed and status_["passed"],
        "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "anchors": rows,
        "config": status_["config"],
        "baseline": status_["baseline"],
        "drift": status_["drift"],
        "note": "A pipeline change must reproduce both anchors inside tolerance, under the "
                "rubric fingerprint recorded in data/gate_baseline.json, before a run starts.",
    }
