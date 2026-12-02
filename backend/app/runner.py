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
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import db, gate, store
from . import llm, researcher, tracing
from .scoring import (
    ANCHOR_VERSION,
    MECHANICAL_PROCEDURES,
    assess,
    load_anchors,
    rubric_fingerprint,
)

BASE = Path(__file__).resolve().parents[2]
ANCHORS = load_anchors(BASE / "data" / "anchors.json")

STAGES = ("research", "propose", "validate", "compute", "review", "publish")

STAGE_LABELS = {
    "research": "Research — register the supplied documents and record their provenance",
    "propose": "Propose (Sherlock) — choose an anchor per dimension, cite sources",
    "validate": "Validate (Watson) — an independent pass tries to break each anchor",
    "compute": "Compute — code turns surviving anchors into the score and verdict",
    "review": "Review — route to a human queue; attestations recorded per field",
    "publish": "Publish — record becomes visible with its rule and trace attached",
}

SPECS: list[dict] = json.loads((BASE / "data" / "specs.json").read_text())
JOBS: dict[str, dict] = {}

_UNBOUND_REGISTRATION = {"", "—", "-", "–", "unknown", "n/a", "na"}
_REGISTRATION_PATTERNS = (
    re.compile(r"Company number:\s*([A-Za-z0-9]+)", re.IGNORECASE),
    re.compile(r"Central Index Key \(CIK\):\s*(\d+)", re.IGNORECASE),
    re.compile(r"NZBN:\s*(\d{13})"),
)


# ── specifications ───────────────────────────────────────────────────────────
def spec(spec_id: str) -> dict | None:
    """The spec with this id, or None."""
    return next((s for s in SPECS if s["id"] == spec_id), None)


def registration_is_unbound(value: str | None) -> bool:
    """True when the record has no real registration number."""
    return (value or "").strip().lower() in _UNBOUND_REGISTRATION


def registration_from_extract(doc: dict) -> str | None:
    """A registration number a registry extract actually bound, or None."""
    explicit = (doc.get("registration") or "").strip()
    if explicit and not registration_is_unbound(explicit):
        return explicit
    body = doc.get("body") or ""
    for pattern in _REGISTRATION_PATTERNS:
        match = pattern.search(body)
        if match:
            return match.group(1)
    return None


def bind_registration(spec_dict: dict) -> str | None:
    """The registration to publish.

    A number the operator already supplied is kept. A placeholder is replaced by
    the number on a ``registry_extract`` document. None means a live publish
    must refuse: nothing bound the record to a legal entity.
    """
    current = (spec_dict.get("registration") or "").strip()
    if not registration_is_unbound(current):
        return current
    for eid in spec_dict.get("document_ids") or []:
        doc = store.evidence(eid)
        if not doc or doc.get("kind") != "registry_extract":
            continue
        number = registration_from_extract(doc)
        if number:
            return number
    return None


def delete_spec(spec_id: str) -> bool:
    """Remove a runtime spec. Fixture specs (from specs.json) are not deletable."""
    s = spec(spec_id)
    if not s or not s.get("live"):
        return False
    SPECS[:] = [x for x in SPECS if x["id"] != spec_id]
    if db.enabled():
        db.delete_spec(spec_id)
    return True


def _next_id() -> str:
    known = set(store.all_records())
    if db.enabled():
        # A deleted record keeps its history, so its id is never handed out again.
        known.update(db.record_ids())
    ids = [cid for cid in known if cid.startswith("CP-")]
    nums = [int(c.split("-")[1]) for c in ids if c.split("-")[1].isdigit()]
    return f"CP-{(max(nums) + 1):04d}" if nums else "CP-0001"


# ── jobs ─────────────────────────────────────────────────────────────────────
def create_job(spec_id: str, actor: str = "operator", mode: str | None = None) -> dict:
    """Queue a job for a spec. Mode defaults to replay for fixture specs."""
    s = spec(spec_id)
    if not s:
        raise KeyError(spec_id)
    # A run may not start under a rubric nobody baselined. This is the gate, not a
    # warning: a scoring change has to be an event, not a side effect of editing a file.
    gate.require_baseline()
    if mode is None:
        # Only a counterparty supplied at runtime goes live. The fixture specs exist to
        # demonstrate replay and must stay replay even when a key is present.
        mode = "live" if (s.get("live") and llm.available()) else "replay"
    mode = mode.lower()
    if mode == "live" and not llm.available():
        mode = "replay"
    job = {
        "id": f"JOB-{uuid.uuid4().hex[:8]}",
        "spec_id": spec_id,
        "legal_name": s["legal_name"],
        "actor": actor,
        "mode": mode,
        "stage_index": 0,
        "status": "queued",
        "events": [],
        "record_id": None,
        "verdict": None,
        "score": None,
        "proposal": None,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    JOBS[job["id"]] = job
    _save(job)
    return job


def create_spec(entity: dict, documents: list[dict] | None = None,
                research: bool = False) -> dict:
    """Add a counterparty at runtime.

    Either the operator supplies documents, or `research=True` lets the Sherlock pass go and
    find public evidence itself. Both paths produce evidence rows with real provenance.
    """
    documents = documents or []
    if not documents and not research:
        raise ValueError("supply at least one document, or set research=True")
    ids = []
    for i, doc in enumerate(documents, start=1):
        eid = f"EV-L{int(datetime.now(timezone.utc).timestamp()) % 100000}{i}"
        store.add_evidence({
            "id": eid,
            "title": doc.get("title") or f"Document {i}",
            "issuer": doc.get("issuer") or "supplied",
            "date": doc.get("date") or datetime.now(timezone.utc).date().isoformat(),
            "kind": doc.get("kind") or "supplied",
            "body": (doc.get("body") or "").strip()[:20000],
        })
        ids.append(eid)

    spec_dict = {
        "id": f"SPEC-{uuid.uuid4().hex[:6].upper()}",
        "legal_name": entity["legal_name"].strip(),
        "jurisdiction": (entity.get("jurisdiction") or "").strip(),
        "registration": (entity.get("registration") or "").strip() or "—",
        "sector": (entity.get("sector") or "").strip() or "—",
        "tier": entity.get("tier") or "T2_STANDARD",
        "dimensions": {dim: {"score": None, "confidence": "low", "summary": "", "sources": ids,
                             "no_evidence": False} for dim in ANCHORS["dimensions"]},
        "disqualifier_candidates": [],
        "live": True,
        "research": research,
        "document_ids": ids,
    }
    SPECS.append(spec_dict)
    if db.enabled():
        db.save_spec(spec_dict)
    return spec_dict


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


def _save(job: dict, spec_dict: dict | None = None) -> None:
    """Keep the job, and the spec it is mutating, across a restart."""
    JOBS[job["id"]] = job
    if not db.enabled():
        return
    db.save_job(job)
    if spec_dict is not None:
        db.save_spec(spec_dict)


def _replace_spec(body: dict) -> None:
    for index, existing in enumerate(SPECS):
        if existing["id"] == body["id"]:
            SPECS[index] = body
            return
    SPECS.append(body)


def load_persisted() -> None:
    """Reload jobs and runtime specs from Postgres. No-op without a database."""
    if not db.enabled():
        return
    for body in db.load_specs():
        _replace_spec(body)
    JOBS.clear()
    for body in db.load_jobs():
        JOBS[body["id"]] = body


def _watson_verdicts(spec_dict: dict, checks) -> dict[str, tuple[str, str]]:
    """Watson's (verdict, reason) for every dimension that makes a claim.

    Driven by the claims, not by the reply: a dimension Watson did not answer for, or
    answered in the wrong shape, is ``insufficient``. Silence is not confirmation.
    """
    checks = checks if isinstance(checks, dict) else {}
    out = {}
    for dim, current in spec_dict["dimensions"].items():
        # A mechanical dimension carries facts rather than a producer score, and it is
        # validated too: the fence is on the claim, not on the shape it takes.
        if current.get("score") is None and not (
                current.get("facts") and ANCHORS["dimensions"].get(dim, {}).get("mechanical")):
            continue
        answer = checks.get(dim)
        if isinstance(answer, dict) and answer.get("verdict"):
            out[dim] = (str(answer["verdict"]).lower(), answer.get("reason", ""))
        else:
            out[dim] = ("insufficient", "The validator returned no verdict for this dimension.")
    return out


class JobBusy(RuntimeError):
    """A step was requested while another step of the same job was still running."""


# One lock per job. Requests are served on a thread pool, and two overlapping steps would
# run one stage twice and then count it twice, skipping the stage after it. In-process
# only: this assumes a single server process.
_LOCKS: dict[str, threading.Lock] = {}


def step(job_id: str) -> dict:
    """Advance one stage. Returns the event, plus job state."""
    if job_id not in JOBS:
        raise KeyError(job_id)
    lock = _LOCKS.setdefault(job_id, threading.Lock())
    if not lock.acquire(blocking=False):
        raise JobBusy(f"{job_id} is already running a step")
    try:
        with tracing.job(job_id):
            return _step(job_id)
    finally:
        lock.release()


def _step(job_id: str) -> dict:
    job = JOBS.get(job_id)
    if not job:
        raise KeyError(job_id)
    if job["status"] in ("complete", "failed"):
        return {"job": job, "event": None, "done": True}

    stage = STAGES[job["stage_index"]]
    s = spec(job["spec_id"])
    if s is None:
        job["status"] = "failed"
        ev = _event(job, stage, f"specification {job['spec_id']} was deleted — the run cannot "
                    "continue", ok=False)
        _save(job)
        return {"job": job, "event": ev, "done": True}

    if stage == "research":
        cited = sorted({e for d in s["dimensions"].values() for e in d.get("sources", [])})
        if s.get("research") and job["mode"] != "live":
            # Research is live-only. In replay mode it is silently dropped today, which
            # reads as "0 documents"; fail loud instead of pretending nothing was asked.
            job["status"] = "failed"
            ev = _event(job, stage,
                        "research requested but the server is in replay mode — set "
                        "OPENROUTER_API_KEY (or ANTHROPIC_API_KEY) and TAVILY_API_KEY, "
                        "then restart", ok=False)
            _save(job, s)
            return {"job": job, "event": ev, "done": True}
        if job["mode"] == "live" and s.get("research"):
            if not researcher.available():
                job["status"] = "failed"
                ev = _event(job, stage,
                            "research requested but no search provider is configured "
                            "(TAVILY_API_KEY)", ok=False)
                _save(job, s)
                return {"job": job, "event": ev, "done": True}
            found = researcher.research(s, ANCHORS)
            ids = []
            for i, doc in enumerate(found["documents"], start=1):
                eid = f"EV-R{int(datetime.now(timezone.utc).timestamp()) % 100000}{i}"
                store.add_evidence({**doc, "id": eid})
                ids.append(eid)
            s["document_ids"] = ids
            job["research"] = {"gaps": found["gaps"], "searched": found["searched"],
                               "documents": len(ids)}
            qual = [d for d in found["documents"] if d["kind"] != "unclassified"]
            detail = (f"researched {len(found['searched'])} evidence class(es) · "
                      f"{len(ids)} page(s) read · {len(qual)} classified as primary documents · "
                      f"{len(found.get('dropped') or [])} rejected for identity · "
                      f"{len(found['gaps'])} class(es) not found")
            ev = _event(job, stage, detail, ok=bool(qual), sources=ids,
                        gaps=found["gaps"])
        elif job["mode"] == "live":
            # Nothing is retrieved. Say so, rather than borrowing the vocabulary of a
            # stage that does not exist in this build.
            detail = (f"{len(cited)} supplied document(s) registered — no retrieval performed "
                      f"in this build, and no claim is made beyond what you supplied")
            ev = _event(job, stage, detail, ok=True, sources=cited)
        else:
            missing = [k for k, d in s["dimensions"].items() if not d.get("sources")]
            detail = (f"{len(cited)} documents retrieved and referenced · "
                      f"{len(missing)} dimension(s) returned no source")
            ev = _event(job, stage, detail, ok=not missing, sources=cited)

    elif stage == "propose":
        if job["mode"] == "live":
            docs = [store.evidence(e) for e in s.get("document_ids", [])]
            docs = [d for d in docs if d]
            # Coverage is decided here, from the document classes supplied and the rubric's
            # requirement per dimension. A dimension with no qualifying evidence is never
            # put to the model, so it cannot be talked into an anchor.
            cov = llm.coverage(ANCHORS, docs)
            asked = [d for d in ANCHORS["dimensions"] if cov[d]]
            missing = [d for d in ANCHORS["dimensions"] if not cov[d]]
            try:
                res = llm.propose(ANCHORS, s, docs, dims=asked)
            except llm.ProposalError as e:
                job["status"] = "failed"
                ev = _event(job, stage, f"proposal refused: {e}", ok=False)
                _save(job, s)
                return {"job": job, "event": ev, "done": True}

            # Take the model's anchors and summaries; keep the record shape the scorer expects.
            s["dimensions"] = {
                dim: {
                    "score": d.get("score"),
                    "confidence": d.get("confidence", "low"),
                    "summary": d.get("summary", ""),
                    "sources": d.get("sources") or [],
                    # A mechanical dimension arrives as facts, not a score. Either shape
                    # counts as a claim; neither counts without a source.
                    "facts": d.get("facts") or {},
                    "no_evidence": (
                        (d.get("score") is None and not d.get("facts"))
                        or not (d.get("sources") or [])
                    ),
                }
                for dim, d in res["dimensions"].items()
            }
            for dim in missing:
                req = ANCHORS["dimensions"][dim].get("requires") or []
                s["dimensions"][dim] = {
                    "score": None,
                    "confidence": "n/a",
                    "summary": ("No qualifying evidence supplied — this dimension requires "
                                f"{', '.join(req)}. Not put to the model."),
                    "sources": [],
                    "no_evidence": True,
                }
            usage = res.get("usage") or {}
            job["proposal"] = {
                "model": res["model"],
                "attempts": res["attempts"],
                "prompt_hash": res["prompt_hash"],
                "input_tokens": usage.get("input_tokens") or usage.get("prompt_tokens"),
                "output_tokens": usage.get("output_tokens") or usage.get("completion_tokens"),
                "cost_usd": res.get("cost_usd") or 0.0,
            }
            detail = (
                f"live proposal · {res['model']} · attempt {res['attempts']} · "
                f"{job['proposal']['input_tokens'] or '?'} in / "
                f"{job['proposal']['output_tokens'] or '?'} out tokens · "
                f"${job['proposal']['cost_usd']:.4f} · "
                f"{len(asked)} of {len(ANCHORS['dimensions'])} dimension(s) had qualifying "
                f"evidence; {len(missing)} not put to the model"
            )
            ev = _event(job, stage, detail, proposal=res["dimensions"],
                        model=res["model"], prompt_hash=res["prompt_hash"])
        else:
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
        if job["mode"] == "live" and job.get("proposal"):
            docs = [d for d in (store.evidence(e) for e in s.get("document_ids", [])) if d]
            try:
                check = llm.validate_proposal(ANCHORS, s, docs, s["dimensions"])
            except llm.ProposalError as e:
                # A validator that cannot run must not silently pass the producer's work.
                job["status"] = "failed"
                ev = _event(job, stage, f"validation could not run: {e}", ok=False)
                _save(job, s)
                return {"job": job, "event": ev, "done": True}

            checks = check["checks"]
            cost = check.get("cost_usd") or 0.0
            upheld, refused = [], {}
            for dim, (v, reason) in _watson_verdicts(s, checks).items():
                if v == "confirmed":
                    upheld.append(dim)
                else:
                    refused[dim] = (v, reason)

            # Re-anchor: one bounded chance for the producer to land a supportable claim
            # rather than the over-reached anchor Watson refused. Fail closed only at the end.
            reanchored = []
            if refused:
                feedback = {d: r for d, (_, r) in refused.items()}
                try:
                    re_res = llm.propose(ANCHORS, s, docs, dims=list(refused), feedback=feedback)
                except llm.ProposalError:
                    re_res = None
                if re_res and re_res.get("dimensions"):
                    for dim, d in re_res["dimensions"].items():
                        s["dimensions"][dim] = {
                            "score": d.get("score"),
                            "confidence": d.get("confidence", "low"),
                            "summary": d.get("summary", ""),
                            "sources": d.get("sources") or [],
                            "facts": d.get("facts") or {},
                            "no_evidence": (
                                (d.get("score") is None and not d.get("facts"))
                                or not (d.get("sources") or [])
                            ),
                        }
                    cost += re_res.get("cost_usd") or 0.0
                    reanchored = list(re_res["dimensions"].keys())
                    try:
                        re_check = llm.validate_proposal(ANCHORS, s, docs, s["dimensions"])
                    except llm.ProposalError:
                        re_check = None
                    if re_check:
                        cost += re_check.get("cost_usd") or 0.0
                        answers = re_check.get("checks")
                        for dim, (v, reason) in _watson_verdicts(s, answers).items():
                            # A confirmed dimension that was not re-proposed has not
                            # changed, so silence about it this time withdraws nothing.
                            if dim in upheld and dim not in answers:
                                continue
                            if v == "confirmed":
                                if dim not in upheld:
                                    upheld.append(dim)
                                refused.pop(dim, None)
                            else:
                                if dim in upheld:
                                    upheld.remove(dim)
                                refused[dim] = (v, reason)

            # Whatever still stands refused is nulled — the fail-closed gate.
            downgraded = []
            for dim, (v, reason) in refused.items():
                current = s["dimensions"].get(dim)
                downgraded.append((dim, v, reason))
                s["dimensions"][dim] = {
                    **s["dimensions"][dim],
                    "producer_score": current.get("score"),
                    "producer_facts": current.get("facts") or {},
                    "score": None,
                    "facts": {},
                    "validator_verdict": v,
                    "summary": (
                        f"[Watson: {v}] {reason} "
                        + (f"Claimed facts {current.get('facts') or {}} not upheld."
                           if current.get("score") is None
                           else f"Original anchor {current.get('score')} not upheld.")
                    ),
                    "no_evidence": True,
                }

            job["validation"] = {
                "model": check.get("model"),
                "cost_usd": cost,
                "upheld": upheld,
                "downgraded": [d for d, _, _ in downgraded],
                "reanchored": reanchored,
            }
            base = (job.get("proposal") or {}).get("cost_usd") or 0.0
            job.setdefault("proposal", {})["cost_usd"] = round(base + cost, 6)
            detail = (f"independent pass · {check.get('model')} · {len(upheld)} upheld · "
                      f"{len(downgraded)} refused and set to null")
            if reanchored:
                detail += f" · re-anchored {len(reanchored)} after refusal"
            if downgraded:
                detail += " (" + ", ".join(f"{d}: {v}" for d, v, _ in downgraded) + ")"
            ev = _event(job, stage, detail, ok=not downgraded, checks=checks)
        else:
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
        if job["mode"] == "live":
            # Backstop for the fail-closed gate: no record without a completed validation,
            # however the job's stage counter got here.
            if not job.get("validation"):
                job["status"] = "failed"
                ev = _event(job, stage, "refused: this live job has no completed validation, "
                            "so its anchors were never checked — start a new run", ok=False)
                _save(job, s)
                return {"job": job, "event": ev, "done": True}
            bound = bind_registration(s)
            if bound is None:
                job["status"] = "failed"
                ev = _event(
                    job, stage,
                    "refused: a live record needs a registration number bound by a "
                    "registry extract before it can publish",
                    ok=False,
                )
                _save(job, s)
                return {"job": job, "event": ev, "done": True}
            s["registration"] = bound
        rec = _to_record(job, s)
        store.add(rec, actor=job.get("actor"))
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
    _save(job, s)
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
        mechanical = ANCHORS["dimensions"].get(dim, {}).get("mechanical")
        if mechanical and d.get("score") is not None:
            computed, _ = MECHANICAL_PROCEDURES[mechanical["procedure"]](d.get("facts") or {})
            if computed is not None and computed != int(d["score"]):
                flags.append({
                    "type": "mechanical_anchor_mismatch", "confidence": "high", "dimension": dim,
                    # The procedure already won — the published anchor is the computed one.
                    # The flag exists so a person can see the corpus moved and re-baseline it
                    # deliberately rather than discovering it in a score.
                    "rationale": (f"The stated facts compute anchor {computed}; the record carried "
                                  f"{d['score']}. The computed anchor is what was published."),
                })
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
            # A live run with tracing on carries its Langfuse trace ID. Replay makes no
            # model calls, so there is no trace for it to point at.
            "trace_id": ((job["mode"] == "live" and tracing.trace_id(job["id"]))
                         or uuid.uuid4().hex),
            "model": (job.get("proposal") or {}).get("model") or "replay",
            # Derived from the prompt text, never a literal: a hardcoded version string
            # kept naming a prompt that had moved (the same defect as a stale rubric version).
            "prompt_version": llm.prompt_version(),
            "validator_prompt_version": llm.validator_prompt_version(),
            "rubric_sha": rubric_fingerprint(),
            "cost_usd": round((job.get("proposal") or {}).get("cost_usd") or 0.0, 6),
            "started_at": job["created_at"],
            "mode": job.get("mode", "replay"),
            "prompt_hash": (job.get("proposal") or {}).get("prompt_hash"),
        },
        "corrections": [],
    }


def reset() -> None:
    """Drop jobs and runtime counterparties; return to the seeded fixtures."""
    JOBS.clear()
    store.reset()
    SPECS[:] = json.loads((BASE / "data" / "specs.json").read_text())
    if db.enabled():
        db.clear_jobs_and_specs()
