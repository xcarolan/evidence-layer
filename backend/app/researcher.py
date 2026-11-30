"""Sherlock — the research agent.

The producer's job in production is not to write prose, it is to go and find evidence and
declare where each piece came from. This module does that against public sources, and it
refuses to pretend:

  * Every document carries a real URL, a retrieval timestamp and a content hash. Nothing is
    synthesised. If a fetch fails, the document does not exist.
  * A page is only admitted to a dimension's evidence pool if it was classified into one of
    the evidence classes that dimension requires. Unclassified pages qualify for nothing.
  * A dimension the searches could not source is recorded as a gap, and stays unscored.

The discovery plan is explicit and per-class. That is deliberate: it makes "what was
looked for" auditable, which is the part a bank reviewer actually asks about.
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import date

import httpx

from . import llm, registries

TAVILY_SEARCH = "https://api.tavily.com/search"
TAVILY_EXTRACT = "https://api.tavily.com/extract"

MAX_DOCS = 10
MAX_PER_CLASS = 2
BODY_CHARS = 6000

# Per evidence class, the questions a researcher would actually ask. Keys must cover every
# class any dimension requires, or that dimension can never be satisfied.
PLAN: dict[str, list[str]] = {
    "financial_statements": ['"{name}" annual report audited financial statements',
                             '"{name}" revenue profit filing'],
    "audited_accounts": ['"{name}" accounts filed company number',
                         '"{name}" annual accounts PDF auditor'],
    "credit_report": ['"{name}" credit rating agency report'],
    "sanctions_screening": ['"{name}" sanctions screening OFAC EU consolidated list'],
    "adverse_media_search": ['"{name}" lawsuit investigation fine regulator',
                             '"{name}" complaint enforcement action'],
    "attestation": ['"{name}" SOC 2 Type II report trust centre'],
    "security_assessment": ['"{name}" security page encryption access controls',
                            '"{name}" penetration test vulnerability disclosure'],
    "certification_portal": ['"{name}" trust center ISO 27001 certification'],
    "registry_extract": ['"{name}" Companies House registration number',
                         '"{name}" OpenCorporates company profile'],
    "ownership_filing": ['"{name}" beneficial owner persons with significant control'],
    "continuity_plan": ['"{name}" business continuity plan disaster recovery'],
    "sla_terms": ['"{name}" terms of service uptime SLA'],
    "service_contract": ['"{name}" master services agreement data processing addendum'],
}

CLASSIFIER_SYSTEM = """You classify source documents into evidence classes. You do not assess
the company, and you must not infer what a document probably says.

For each document, choose exactly one class from the allowed list, or "unclassified" if the
document is marketing copy, a blog post, a press release, a third-party profile, or anything
else that is not a primary document of that class.

A page that merely *mentions* a certification is not the certification. A vendor's own
marketing claim about SOC 2 is "unclassified" unless the page is a trust portal listing
attestations. Absence of a document is never a class.

You are also confirming identity. Each document must be about the subject entity named in the
prompt. A document about a different entity — a same-named firm in another jurisdiction, a
parent or subsidiary, or an unrelated company — is not evidence about the subject, whatever
its class, and must be marked "subject": false.

Return JSON only: {"<url>": {"class": "<allowed class or unclassified>", "reason": "<short>", "subject": <true|false>}}"""


def tavily_key() -> str:
    """The search provider key, or an empty string."""
    return os.getenv("TAVILY_API_KEY") or os.getenv("TAVILY") or ""


def available() -> bool:
    """True when web search can run."""
    return bool(tavily_key())


def classes(anchors: dict) -> list[str]:
    """Evidence classes that can satisfy a dimension."""
    out: set[str] = set()
    for d in anchors["dimensions"].values():
        out.update(d.get("requires") or [])
    return sorted(out)


# Identity evidence proves an entity exists and is registered. It satisfies no scored
# dimension, but it is still worth retrieving, so it is searched without being required.
IDENTITY_CLASSES = {"registry_extract"}


def search_classes(anchors: dict) -> list[str]:
    """Everything to search, including identity classes nobody scores."""
    return sorted(set(classes(anchors)) | IDENTITY_CLASSES)


def _search(query: str, limit: int = 4) -> list[dict]:
    key = tavily_key()
    if not key:
        return []
    try:
        r = httpx.post(TAVILY_SEARCH, timeout=45,
                       json={"api_key": key, "query": query, "max_results": limit,
                             "search_depth": "advanced"})
        if r.status_code != 200:
            return []
        return r.json().get("results", []) or []
    except Exception:
        return []


def _extract(urls: list[str]) -> dict[str, str]:
    if not urls:
        return {}
    key = tavily_key()
    try:
        r = httpx.post(TAVILY_EXTRACT, timeout=90, json={"api_key": key, "urls": urls})
        if r.status_code != 200:
            return {}
        out = {}
        for item in r.json().get("results", []) or []:
            if item.get("url") and item.get("raw_content"):
                out[item["url"]] = item["raw_content"]
        return out
    except Exception:
        return {}


def discover(entity: dict, anchors: dict, only: list[str] | None = None) -> tuple[list[dict], list[dict]]:
    """Search every class in the plan. `only` restricts it to classes still missing."""
    name = entity["legal_name"]
    jurisdiction = entity.get("jurisdiction") or ""
    candidates, searched = [], []
    seen: set[str] = set()

    for klass in (only if only is not None else search_classes(anchors)):
        queries = PLAN.get(klass, [])
        searched.append({"class": klass, "queries": [q.format(name=name) for q in queries]})
        per_class = 0
        for q in queries:
            if per_class >= MAX_PER_CLASS:
                break
            query = q.format(name=name) + (f" {jurisdiction}" if jurisdiction else "")
            for hit in _search(query):
                url = hit.get("url", "")
                if not url or url in seen:
                    continue
                seen.add(url)
                candidates.append({"url": url, "title": hit.get("title", "")[:160],
                                   "class_hint": klass, "snippet": hit.get("content", "")[:400]})
                per_class += 1
                if per_class >= MAX_PER_CLASS or len(candidates) >= MAX_DOCS:
                    break
            if len(candidates) >= MAX_DOCS:
                break
    return candidates[:MAX_DOCS], searched


def classify(anchors: dict, candidates: list[dict], bodies: dict[str, str],
             entity: dict | None = None) -> dict[str, dict]:
    """One model call to label what each page is, and whether it is about the subject.

    A page that is not about the subject entity — however well it matches a class — is
    marked ``subject: False`` and is never admitted as evidence. This is the F1 fence:
    identity is a fact the classifier must establish, not an inference from a search hit.
    """
    allowed = classes(anchors)
    if not candidates:
        return {}
    blocks = []
    for c in candidates:
        body = (bodies.get(c["url"]) or c.get("snippet") or "")[:1200]
        blocks.append(f"URL: {c['url']}\nTITLE: {c['title']}\nTEXT: {body}")
    subject = ""
    if entity:
        subject = f"Subject entity: {entity['legal_name']}"
        if entity.get("jurisdiction"):
            subject += f" ({entity['jurisdiction']})"
    prompt = (
        (subject + "\n\n" if subject else "")
        + f"Allowed classes: {', '.join(allowed)}\n\n"
        + "\n\n---\n\n".join(blocks)
        + "\n\nReturn JSON only, keyed by URL."
    )
    try:
        out = llm._call(CLASSIFIER_SYSTEM, prompt, llm.VALIDATOR_MODEL)
    except llm.ProposalError:
        return {}
    labels = out.get("data") or {}
    clean = {}
    for url, v in labels.items():
        if not isinstance(v, dict):
            continue
        klass = str(v.get("class", "")).strip()
        clean[url] = {"class": klass if klass in allowed else "unclassified",
                      "reason": str(v.get("reason", ""))[:200],
                      "subject": v.get("subject", True)}
    return clean


def research(entity: dict, anchors: dict) -> dict:
    """Full pass: registries first, then web search for whatever is still missing."""
    primary = registries.primary_sources(entity)
    documents = list(primary["documents"])
    have = {d["kind"] for d in documents}

    # Do not spend a search on a class a registry has already settled. A register entry
    # outranks a web page, and searching anyway would invite a weaker document to compete
    # with a primary one.
    missing = [c for c in search_classes(anchors) if c not in have]
    candidates, searched = discover(entity, anchors, only=missing)
    bodies = _extract([c["url"] for c in candidates])
    labels = classify(anchors, candidates, bodies, entity)

    dropped = []
    for c in candidates:
        body = bodies.get(c["url"])
        label = labels.get(c["url"], {"class": "unclassified", "reason": "not classified",
                                      "subject": True})
        if not body:
            continue          # a page we could not actually read is not evidence
        if label.get("subject") is False:
            dropped.append({"url": c["url"], "title": c["title"],
                            "reason": label.get("reason", "")})
            continue          # a page about a different entity is not evidence
        documents.append({
            "title": c["title"] or c["url"],
            "issuer": c["url"].split("/")[2] if "//" in c["url"] else "web",
            "date": date.today().isoformat(),
            "url": c["url"],
            "retrieved_at": date.today().isoformat(),
            "kind": label["class"],
            "classification_reason": label["reason"],
            "sha256": hashlib.sha256(body.encode()).hexdigest()[:16],
            "body": body[:BODY_CHARS],
        })

    found = {d["kind"] for d in documents if d["kind"] != "unclassified"}
    gaps = list(primary["gaps"])
    for klass in classes(anchors):
        if klass not in found:
            gaps.append({"class": klass,
                         "source": "web search" if klass in missing else "registry",
                         "note": "no qualifying document found"})

    return {"documents": documents, "gaps": gaps, "searched": searched,
            "dropped": dropped,
            "registry": primary.get("available", {}), "registry_notes": primary.get("notes", [])}
