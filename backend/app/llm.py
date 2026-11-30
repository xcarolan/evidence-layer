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

import httpx

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

DEFAULT_MODEL = os.getenv("EVIDENCE_MODEL", "anthropic/claude-sonnet-4.6")
MAX_TOKENS = int(os.getenv("EVIDENCE_MAX_TOKENS", "2000"))

SYSTEM = """You are assessing a third party against a fixed rubric of five dimensions.

For each dimension you must choose exactly one anchor value from -2 to +2, or null if the
evidence does not support any anchor.

Rules you must follow:
- Cite ONLY evidence IDs that appear in the supplied bundle. Inventing an identifier, or
  naming a document that was not supplied, invalidates the whole response.
- Cite only evidence that actually addresses the dimension. Do not attach an unrelated
  document to a score just to satisfy the "must cite something" rule.
- A dimension the bundle does not address gets score null. Null is the correct and
  expected answer for an uncovered dimension — it is not a failure to answer.
- Never use 0 to mean "unknown". A 0 anchors a middling assessment of evidence you
  actually have. If you do not have the evidence, the answer is null, not 0.
- The summary must justify the anchor you chose. If the evidence contradicts the anchor,
  choose the anchor the evidence supports, not the one that reads better.
- confidence is one of: high, medium, low.

Return JSON only, no prose, in exactly this shape:
{"dimensions": {"<dimension_key>": {"score": <int -2..2 or null>, "confidence": "<high|medium|low>", "summary": "<2-4 sentences>", "sources": ["<evidence id>", ...]}}}
"""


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
    p = provider()
    return ((p == "openrouter" and bool(os.getenv("OPENROUTER_API_KEY")))
            or (p == "anthropic" and bool(os.getenv("ANTHROPIC_API_KEY"))))


class ProposalError(RuntimeError):
    pass


def _anchor_text(anchors: dict, dimension: str) -> str:
    d = anchors["dimensions"][dimension]
    lines = [f"{k}: {v}" for k, v in sorted(d["anchors"].items(), key=lambda kv: -int(kv[0]))]
    return f"### {dimension} — weight {d['weight']}\n" + "\n".join(lines)


def build_prompt(anchors: dict, entity: dict, evidence: list[dict]) -> str:
    bundle = "\n\n".join(
        f"[{e['id']}] {e['title']} — issued by {e['issuer']} on {e['date']} ({e['kind']})\n{e['body']}"
        for e in evidence
    )
    rubric = "\n\n".join(_anchor_text(anchors, dim) for dim in anchors["dimensions"])
    return (
        f"Counterparty: {entity['legal_name']} ({entity['jurisdiction']}), "
        f"sector {entity['sector']}.\n\n"
        f"RUBRIC\n{rubric}\n\n"
        f"EVIDENCE BUNDLE — you may cite only these identifiers\n{bundle}\n\n"
        f"Assess all {len(anchors['dimensions'])} dimensions."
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


def _call(system: str, user: str, model: str) -> dict:
    p = provider()
    if p == "openrouter":
        return _call_openrouter(system, user, model)
    if p == "anthropic":
        return _call_anthropic(system, user, model)
    raise ProposalError("no live provider configured")


def _call_anthropic(system: str, user: str, model: str) -> dict:
    key = os.getenv("ANTHROPIC_API_KEY", "")
    if not key:
        raise ProposalError("ANTHROPIC_API_KEY is not set")
    # No temperature: current models reject it as deprecated, and reproducibility has
    # to come from the prompt and the validator rather than a sampling knob.
    payload = {"model": model, "max_tokens": MAX_TOKENS, "system": system,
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


def propose(anchors: dict, entity: dict, evidence: list[dict]) -> dict:
    """One live proposal, with citation enforcement and one repair attempt."""
    if not available():
        raise ProposalError("live provider not configured")
    model = DEFAULT_MODEL
    prompt = build_prompt(anchors, entity, evidence)

    allowed = {e["id"] for e in evidence}
    attempts = []

    for attempt in range(2):
        out = _call(SYSTEM, prompt, model)
        attempts.append(out)
        data = out["data"]
        dims = (data or {}).get("dimensions") or {}

        violations = _validate(dims, anchors, allowed)
        if not violations:
            return {
                "dimensions": dims,
                "attempts": len(attempts),
                "model": out["raw_model"],
                "prompt_hash": hashlib.sha256(prompt.encode()).hexdigest()[:16],
                "usage": out["usage"],
                "cost_usd": sum((a.get("cost_usd") or 0) for a in attempts),
                "evidence_ids": sorted(allowed),
            }

        # One repair turn: tell it exactly what was wrong and re-ask.
        prompt = (
            prompt
            + "\n\nYour previous response was rejected:\n- "
            + "\n- ".join(violations)
            + "\n\nReturn the corrected JSON only."
        )

    raise ProposalError(
        "proposal rejected twice: "
        + "; ".join(_validate(attempts[-1]["data"].get("dimensions", {}), anchors, allowed))
    )


def _validate(dims: dict, anchors: dict, allowed: set[str]) -> list[str]:
    """The boundary. Anything the record cannot evidence is refused here."""
    problems = []
    for dim in anchors["dimensions"]:
        if dim not in dims:
            problems.append(f"missing dimension '{dim}'")
            continue
        d = dims[dim]
        score = d.get("score")
        if score is not None and (not isinstance(score, int) or score < -2 or score > 2):
            problems.append(f"{dim}: score must be an integer -2..2 or null")
        sources = d.get("sources") or []
        if not isinstance(sources, list):
            problems.append(f"{dim}: sources must be a list")
            continue
        unknown = [s for s in sources if s not in allowed]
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
