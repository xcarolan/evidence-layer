"""Live model proposals.

Replay mode is the default: deterministic, free, and honest about what it demonstrates.
Live mode replaces the "propose" stage with a real call to a model over the supplied
evidence bundle.

The important part is not the call. It is the boundary around it:

  * The model may only cite evidence IDs it was given. A proposal that invents a
    source is rejected and re-asked once. An unciteable claim cannot enter the record.
  * The model returns anchors, not a score. The aggregate is still computed in code.
  * Every call records provider, model, prompt hash, token counts and cost, so the
    record can be traced to the run that produced it.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import httpx

from . import tracing

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

DEFAULT_MODEL = os.getenv("EVIDENCE_MODEL", "anthropic/claude-sonnet-4.6")
MAX_TOKENS = int(os.getenv("EVIDENCE_MAX_TOKENS", "2000"))
VALIDATOR_MODEL = os.getenv("EVIDENCE_VALIDATOR_MODEL", DEFAULT_MODEL)

# Determinism: a fixed seed plus temperature 0 makes a live call a function of its input
# rather than a sample from a distribution — the precondition for re-measuring the flag
# signature across runs (F10). Still best-effort: a provider may route to a different
# backend, so this is an input to the measurement, not a guarantee on the provider side.
DETERMINISTIC_SEED = int(os.getenv("EVIDENCE_SEED", "0"))

PROMPT_DIR = Path(__file__).resolve().parents[2] / "data" / "prompts"


def load_prompt(name: str) -> str:
    """Read a prompt from data/prompts/<name>.md so wording is editable without touching code.

    Read without stripping, so the content — and therefore the content-addressed prompt
    version — round-trips exactly with the literal it replaced.
    """
    return (PROMPT_DIR / f"{name}.md").read_text()

SYSTEM = load_prompt("producer")


def provider() -> str:
    """openrouter | anthropic | replay

    OpenRouter is preferred because it is what production uses, and because it returns
    the cost of each call — so the record can carry a real number instead of a guess.
    """
    if os.getenv("EVIDENCE_PROVIDER"):
        return os.environ["EVIDENCE_PROVIDER"].strip().lower()
    if os.getenv("OPENROUTER_API_KEY"):
        return "openrouter"
    if os.getenv("ANTHROPIC_API_KEY"):
        return "anthropic"
    return "replay"


def available() -> bool:
    """True when a provider is configured and its key is present."""
    p = provider()
    return ((p == "openrouter" and bool(os.getenv("OPENROUTER_API_KEY")))
            or (p == "anthropic" and bool(os.getenv("ANTHROPIC_API_KEY"))))


class ProposalError(RuntimeError):
    """Raised when a proposal or a validator call cannot be completed."""
    pass


# Anchors that assert a comparison, and the evidence class the comparison needs. The
# anchor is refused unless a document of that class is cited. It is enforced here because
# a model, and its validator, can both talk themselves into "above the sector median".
ANCHOR_EVIDENCE = {("financial_stability", 2): "sector_median"}


def _anchor_text(anchors: dict, dimension: str) -> str:
    d = anchors["dimensions"][dimension]
    lines = [f"{k}: {v}" for k, v in sorted(d["anchors"].items(), key=lambda kv: -int(kv[0]))]
    return f"### {dimension} — weight {d['weight']}\n" + "\n".join(lines)


def qualifying(anchors: dict, evidence: list[dict], dim: str) -> list[dict]:
    """The evidence a dimension is allowed to rest on — decided by the rubric, not the model."""
    required = set(anchors["dimensions"][dim].get("requires") or [])
    found = [e for e in evidence if e.get("kind") in required]
    if found:
        # Comparison data travels with a covered dimension; it cannot cover one by itself.
        extra = {kind for (d, _), kind in ANCHOR_EVIDENCE.items() if d == dim}
        found += [e for e in evidence if e.get("kind") in extra - required]
    return found


def coverage(anchors: dict, evidence: list[dict]) -> dict[str, list[dict]]:
    """Map each dimension to the documents whose class satisfies it."""
    return {dim: qualifying(anchors, evidence, dim) for dim in anchors["dimensions"]}


def _fact_definitions(anchors: dict, dim: str) -> str:
    """The fact vocabulary for a mechanical dimension, one fact + definition per line."""
    meta = anchors["dimensions"][dim]["mechanical"]
    defs = meta.get("definitions") or {}
    lines = []
    for k in meta.get("facts") or []:
        line = f"  - {k}"
        if k in defs:
            line += f": {defs[k]}"
        lines.append(line)
    return "\n".join(lines)


def _mechanical_section(anchors: dict, dim: str) -> str:
    """The prompt block for a dimension whose anchor code, not the model, decides."""
    keys = _fact_definitions(anchors, dim)
    return (
        f"DIMENSION: {dim}\n"
        f"MECHANICAL DIMENSION — DO NOT CHOOSE AN ANCHOR.\n"
        f"Return a \"facts\" object with true/false values, and no score.\n"
        f"Omit any fact the evidence does not establish; omission means unknown, never clean.\n"
        f"Code applies the rubric's decision procedure to these facts. The facts it reads:\n{keys}"
    )


def build_prompt(anchors: dict, entity: dict, evidence: list[dict], dims: list[str]) -> str:
    """Prompt for the asked dimensions, each with only its own evidence."""
    cov = coverage(anchors, evidence)
    sections = []
    for dim in dims:
        docs = "\n\n".join(
            f"[{e['id']}] {e['title']} — issued by {e.get('issuer', 'unknown')} on "
            f"{e.get('date') or e.get('retrieved_at') or 'unknown'} ({e.get('kind')})\n{e['body']}"
            for e in cov[dim]
        )
        head = (_mechanical_section(anchors, dim)
                if anchors["dimensions"][dim].get("mechanical")
                else f"DIMENSION: {dim}\nANCHORS\n{_anchor_text(anchors, dim)}")
        for (gated_dim, anchor), kind in ANCHOR_EVIDENCE.items():
            if gated_dim == dim and not any(e.get("kind") == kind for e in cov[dim]):
                head += (f"\nAnchor {anchor} is NOT available: it needs {kind} evidence and "
                         f"none was supplied. Do not choose it.")
        sections.append(
            f"{head}\nEVIDENCE FOR THIS DIMENSION ONLY — cite nothing else here\n{docs}"
        )
    return (
        f"Counterparty: {entity['legal_name']} ({entity.get('jurisdiction') or 'unknown'}), "
        f"sector {entity.get('sector') or 'unknown'}.\n\n"
        f"Assess exactly these {len(dims)} dimension(s): {', '.join(dims)}.\n"
        f"Each dimension has its own evidence. Cite only identifiers listed under that dimension.\n\n"
        + "\n\n".join(sections)
    )


def _parse_json(text: str) -> dict:
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Tolerate a fenced block; reject anything else rather than guess.
        if "```" in text:
            inner = text.split("```")[1]
            inner = inner.split("\n", 1)[1] if inner.lower().startswith("json") else inner
            return json.loads(inner)
        raise ProposalError(f"model did not return JSON: {text[:200]}")


WATSON_SYSTEM = load_prompt("watson")


def prompt_version() -> str:
    """A stable identifier for the producer prompt currently in force.

    Derived from the prompt text rather than hardcoded. The trace used to carry a literal
    "policy_v7" while the prompt itself moved underneath it — the same stale-constant defect
    the rubric version had (scoring.py). Computed on call, not at import, so a test can show
    it tracks an edit.
    """
    return "prompt-" + hashlib.sha256(SYSTEM.encode()).hexdigest()[:12]


def validator_prompt_version() -> str:
    """The same identifier for Watson's prompt, recorded alongside the producer's."""
    return "watson-" + hashlib.sha256(WATSON_SYSTEM.encode()).hexdigest()[:12]


def _call(system: str, user: str, model: str) -> dict:
    p = provider()
    calls = {"openrouter": _call_openrouter, "anthropic": _call_anthropic}
    if p not in calls:
        raise ProposalError("no live provider configured")
    # Name the trace after the role, recognised by its system prompt.
    role = "producer" if system == SYSTEM else "watson" if system == WATSON_SYSTEM else "classifier"
    return tracing.traced(role, model, system, user, lambda: calls[p](system, user, model))


def _call_anthropic(system: str, user: str, model: str) -> dict:
    key = os.getenv("ANTHROPIC_API_KEY", "")
    if not key:
        raise ProposalError("ANTHROPIC_API_KEY is not set")
    # temperature 0 pins the sampler. Anthropic's `seed` support is model-dependent, so
    # only temperature is pinned here; the OpenRouter path also sends a fixed seed.
    payload = {"model": model, "max_tokens": MAX_TOKENS, "system": system,
               "temperature": 0,
               "messages": [{"role": "user", "content": user}]}
    headers = {"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION,
               "content-type": "application/json"}
    with httpx.Client(timeout=180) as c:
        r = c.post(ANTHROPIC_URL, json=payload, headers=headers)
    if r.status_code != 200:
        raise ProposalError(f"anthropic call failed: {r.status_code} {r.text[:200]}")
    body = r.json()
    text = "".join(b.get("text", "") for b in body.get("content", []) if b.get("type") == "text")
    usage = body.get("usage", {})
    return {"data": _parse_json(text), "usage": usage,
            "raw_model": body.get("model", model), "cost_usd": None}


def _call_openrouter(system: str, user: str, model: str) -> dict:
    key = os.getenv("OPENROUTER_API_KEY", "")
    if not key:
        raise ProposalError("OPENROUTER_API_KEY is not set")
    payload = {
        "model": model,
        "max_tokens": MAX_TOKENS,
        "temperature": 0,
        "seed": DETERMINISTIC_SEED,
        "response_format": {"type": "json_object"},
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
    }
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json",
               "HTTP-Referer": "https://github.com/xcarolan/evidence-layer",
               "X-Title": "evidence-layer"}
    with httpx.Client(timeout=180) as c:
        r = c.post(OPENROUTER_URL, json=payload, headers=headers)
    if r.status_code != 200:
        raise ProposalError(f"openrouter call failed: {r.status_code} {r.text[:200]}")
    body = r.json()
    usage = body.get("usage", {})
    return {"data": _parse_json(body["choices"][0]["message"]["content"]),
            "usage": usage,
            "raw_model": body.get("model", model),
            "cost_usd": usage.get("cost")}


def propose(anchors: dict, entity: dict, evidence: list[dict],
            dims: list[str] | None = None, feedback: dict | None = None) -> dict:
    """One live proposal over the dimensions that actually have qualifying evidence.

    A dimension with no qualifying evidence is never put to the model — the caller sets it
    to null. That is what makes the evidence basis a fact rather than a claim: the model
    cannot assert it had evidence it was never given.
    """
    if not available():
        raise ProposalError("live provider not configured")
    if dims is None:
        dims = list(anchors["dimensions"])
    cov = coverage(anchors, evidence)
    asked = [d for d in dims if cov[d]]
    if not asked:
        return {"dimensions": {}, "attempts": 0, "model": DEFAULT_MODEL,
                "prompt_hash": None, "usage": {}, "cost_usd": 0.0, "evidence_ids": []}

    model = DEFAULT_MODEL
    prompt = build_prompt(anchors, entity, evidence, asked)
    if feedback:
        notes = "\n".join(f"- {d}: {r}" for d, r in feedback.items())
        prompt = (
            prompt
            + "\n\nA prior version of your answer was refused by an independent validator. "
            "Re-read the evidence and claim only what it actually establishes: choose a lower "
            "anchor if you over-reached, claim fewer facts if the evidence does not establish "
            "them, or return null / omit if nothing is supported.\nRefusals:\n"
            + notes
        )
    allowed_by_dim = {d: {e["id"] for e in cov[d]} for d in asked}
    attempts = []

    def _check(proposed: dict) -> list[str]:
        return (_validate(proposed, anchors, allowed_by_dim, asked)
                + _unevidenced_anchors(proposed, cov))

    for _ in range(2):
        out = _call(SYSTEM, prompt, model)
        attempts.append(out)
        data = out["data"]
        proposed = (data or {}).get("dimensions") or {}

        violations = _check(proposed)
        if not violations:
            return {
                "dimensions": {d: proposed[d] for d in asked},
                "attempts": len(attempts),
                "model": out["raw_model"],
                "prompt_hash": hashlib.sha256(prompt.encode()).hexdigest()[:16],
                "usage": out["usage"],
                "cost_usd": sum((a.get("cost_usd") or 0) for a in attempts),
                "evidence_ids": sorted({e for s in allowed_by_dim.values() for e in s}),
            }

        prompt = (
            prompt
            + "\n\nYour previous response was rejected:\n- "
            + "\n- ".join(violations)
            + "\n\nReturn the corrected JSON only."
        )

    raise ProposalError(
        "proposal rejected twice: "
        + "; ".join(_check(attempts[-1]["data"].get("dimensions", {})))
    )


def _unevidenced_anchors(proposed: dict, cov: dict[str, list[dict]]) -> list[str]:
    """Anchors chosen without citing the evidence class they depend on."""
    problems = []
    for (dim, anchor), kind in ANCHOR_EVIDENCE.items():
        d = proposed.get(dim) or {}
        if d.get("score") != anchor:
            continue
        needed = {e["id"] for e in cov.get(dim, []) if e.get("kind") == kind}
        sources = d.get("sources")
        if not isinstance(sources, list) or not needed.intersection(sources):
            problems.append(f"{dim}: anchor {anchor} requires cited {kind} evidence")
    return problems


def validate_proposal(anchors: dict, entity: dict, evidence: list[dict],
                      dimensions: dict) -> dict:
    """Watson — the independent pass over what the producer claimed.

    This is a second model, prompted adversarially, that sees the producer's anchor, its
    reasoning, and the evidence it cited, and is asked to break it. Its verdict, not the
    producer's confidence, decides whether a score survives.
    """
    # A mechanical dimension carries facts rather than a producer anchor, and it still gets
    # an adversarial pass: the claim being checked changes shape, the fence does not.
    def _claims(d: str, v: dict) -> bool:
        if v.get("score") is not None:
            return True
        return bool(v.get("facts")) and bool(anchors["dimensions"][d].get("mechanical"))

    scored = {d: v for d, v in dimensions.items() if _claims(d, v)}
    if not scored:
        return {"checks": {}, "usage": {}, "cost_usd": 0.0, "model": None}

    by_id = {e["id"]: e for e in evidence}
    blocks = []
    for dim, v in scored.items():
        if v.get("facts"):
            cited = [by_id[s] for s in (v.get("sources") or []) if s in by_id]
            doc_txt = "\n\n".join(f"[{e['id']}] {e['title']}\n{e['body']}" for e in cited) or "(nothing cited)"
            blocks.append(
                f"DIMENSION: {dim}\n"
                f"MECHANICAL — you are checking FACTS, not an anchor.\n"
                f"FACT DEFINITIONS:\n{_fact_definitions(anchors, dim)}\n"
                f"PRODUCER CLAIMS THESE FACTS: {json.dumps(v['facts'], sort_keys=True)}\n"
                f"PRODUCER'S REASONING: {v.get('summary', '')}\n"
                f"EVIDENCE IT CITED\n{doc_txt}"
            )
            continue
        anchor_text = anchors["dimensions"][dim]["anchors"].get(str(v["score"]), "")
        cited = [by_id[s] for s in (v.get("sources") or []) if s in by_id]
        doc_txt = "\n\n".join(f"[{e['id']}] {e['title']}\n{e['body']}" for e in cited) or "(nothing cited)"
        blocks.append(
            f"DIMENSION: {dim}\n"
            f"PRODUCER CHOSE anchor {v['score']}, defined as: {anchor_text}\n"
            f"PRODUCER'S REASONING: {v.get('summary', '')}\n"
            f"EVIDENCE IT CITED\n{doc_txt}"
        )
    prompt = (f"Counterparty: {entity['legal_name']}.\n\n"
              + "\n\n".join(blocks) + "\n\nReturn JSON only.")

    out = _call(WATSON_SYSTEM, prompt, VALIDATOR_MODEL)
    return {
        "checks": (out["data"] or {}).get("checks") or {},
        "usage": out["usage"],
        "raw": out["data"],
        "cost_usd": out["cost_usd"],
        "model": out["raw_model"],
    }


def _validate(proposed: dict, anchors: dict, allowed, asked: list[str] | None = None) -> list[str]:
    """The boundary. Anything the record cannot evidence is refused here.

    `allowed` is either {dimension: set(ids)} — the real rule, since each dimension may
    only rest on its own evidence class — or a flat set of ids.
    """
    dims = asked if asked is not None else list(anchors["dimensions"])
    problems = []
    for dim in dims:
        per_dim = allowed.get(dim, set()) if isinstance(allowed, dict) else allowed
        if dim not in proposed:
            problems.append(f"missing dimension '{dim}'")
            continue
        d = proposed[dim]
        mechanical = anchors["dimensions"][dim].get("mechanical")
        if mechanical:
            facts = d.get("facts") or {}
            if not isinstance(facts, dict):
                problems.append(f"{dim}: facts must be an object of booleans")
                continue
            unknown_facts = [k for k in facts if k not in set(mechanical["facts"])]
            if unknown_facts:
                problems.append(f"{dim}: unknown fact(s) {unknown_facts}")
            non_bool = [k for k, v in facts.items() if not isinstance(v, bool)]
            if non_bool:
                problems.append(f"{dim}: fact(s) {non_bool} must be true or false")
            if d.get("score") is not None:
                # The fence around a mechanical dimension is that the digit is not the
                # model's to supply at all — not that it happens to agree.
                problems.append(f"{dim}: mechanical dimension must not carry a score")
            msources = d.get("sources") or []
            if not isinstance(msources, list):
                problems.append(f"{dim}: sources must be a list")
                continue
            if facts and not msources:
                problems.append(f"{dim}: facts claimed with no cited evidence")
            unknown = [s for s in msources if s not in per_dim]
            if unknown:
                problems.append(f"{dim}: cites unidentified evidence {unknown}")
            continue
        if d.get("facts"):
            # Facts are the shape a mechanical dimension takes; anywhere else they are
            # unexplained input that nothing would read.
            problems.append(f"{dim}: facts are only accepted for a mechanical dimension")
        score = d.get("score")
        if score is not None and (not isinstance(score, int) or score < -2 or score > 2):
            problems.append(f"{dim}: score must be an integer -2..2 or null")
        sources = d.get("sources") or []
        if not isinstance(sources, list):
            problems.append(f"{dim}: sources must be a list")
            continue
        unknown = [s for s in sources if s not in per_dim]
        if unknown:
            problems.append(f"{dim}: cites unidentified evidence {unknown}")
        if score is not None and not sources:
            problems.append(f"{dim}: has a score but cites no evidence")
        # A summary that admits the dimension's evidence is absent cannot carry a number.
        # This caught a MODERATE_RISK verdict for a company whose finances were never
        # disclosed — score 0 on an anchor that meant "no data". The phrase list is
        # deliberately narrow: a legitimate "-1: plan exists but untested" summary also
        # contains the words "no evidence", and must not be rejected.
        if score is not None:
            text = (d.get("summary") or "").lower()
            absence = ("no evidence was supplied", "no evidence was provided",
                       "no evidence has been supplied", "not provided in the bundle",
                       "the bundle contains no", "no financial statements",
                       "not determinable from available records", "no attestation available",
                       "nothing documented", "no screening was performed")
            hit = next((m for m in absence if m in text), None)
            if hit:
                problems.append(
                    f"{dim}: summary says '{hit}' yet carries a score — an absent-evidence "
                    f"dimension must be null, not a number"
                )
    return problems
