"""Evidence Layer — a reference implementation of an auditable LLM pipeline.

Run:  uvicorn app.main:app --reload --port 8080

The demo runs in deterministic replay: no model is called, no key is needed, and
every published figure is reproducible from the fixtures. That is deliberate —
reproducibility is the claim.
"""

from __future__ import annotations

import json
import os
import re
from contextlib import asynccontextmanager
from html import escape as _html_escape
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup

from . import db, disqualifiers, gate, llm, operators, runner, store
from .scoring import ANCHOR_VERSION, MIN_COVERAGE, VERDICT_MEANINGS, assess, load_anchors

BASE = Path(__file__).resolve().parents[2]
DATA = BASE / "data"

ANCHORS = load_anchors(DATA / "anchors.json")
DISQUALIFIERS = json.loads((DATA / "disqualifiers.json").read_text())

def boot() -> None:
    """Connect the reference deployment. A missing database leaves the demo path alone."""
    if not db.enabled():
        return
    db.migrate()
    operators.bootstrap()
    store.reload_from_database()
    runner.load_persisted()
    _reload_publication()


@asynccontextmanager
async def lifespan(_app):
    boot()
    yield


app = FastAPI(title="Evidence Layer", version="1.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=BASE / "frontend" / "static"), name="static")
templates = Jinja2Templates(directory=str(BASE / "frontend" / "templates"))


# Evidence bodies can be researched web pages, so a link target is untrusted. Only these
# forms become links: web and mail URLs, a path on this site, or a fragment.
_SAFE_URL = re.compile(r"(?:https?:|mailto:|/|#)", re.IGNORECASE)


def _md_link(m: re.Match) -> str:
    text, url = m.group(1), m.group(2)
    return f'<a href="{url}">{text}</a>' if _SAFE_URL.match(url) else text


def _md_inline(s: str) -> str:
    """Inline markdown — bold, italic, code, links. Input is HTML-escaped first."""
    s = _html_escape(s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"(?<!\*)\*([^*\n]+)\*(?!\*)", r"<em>\1</em>", s)
    s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
    s = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", _md_link, s)
    return s


def md(text: str) -> str:
    """Markdown-lite -> HTML for evidence bodies: paragraphs, headers, lists.

    Fixture bodies are plain prose; researched bodies are extracted markdown. Both come
    out as separated blocks instead of one dense paragraph, without any HTML injection.
    """
    if not text:
        return Markup("")
    html = []
    in_ul = in_ol = False
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            if in_ul:
                html.append("</ul>"); in_ul = False
            if in_ol:
                html.append("</ol>"); in_ol = False
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m:
            if in_ul: html.append("</ul>"); in_ul = False
            if in_ol: html.append("</ol>"); in_ol = False
            lvl = len(m.group(1))
            html.append(f"<h{lvl}>{_md_inline(m.group(2))}</h{lvl}>")
            continue
        m = re.match(r"^[-*+]\s+(.*)$", line)
        if m:
            if in_ol: html.append("</ol>"); in_ol = False
            if not in_ul: html.append("<ul>"); in_ul = True
            html.append(f"<li>{_md_inline(m.group(1))}</li>")
            continue
        m = re.match(r"^\d+[.)]\s+(.*)$", line)
        if m:
            if in_ul: html.append("</ul>"); in_ul = False
            if not in_ol: html.append("<ol>"); in_ol = True
            html.append(f"<li>{_md_inline(m.group(1))}</li>")
            continue
        if in_ul: html.append("</ul>"); in_ul = False
        if in_ol: html.append("</ol>"); in_ol = False
        html.append(f"<p>{_md_inline(line)}</p>")
    if in_ul: html.append("</ul>")
    if in_ol: html.append("</ol>")
    return Markup("".join(html))


templates.env.filters["md"] = md
# Every page that can mutate needs to know whether it sends a key or a session cookie.
templates.env.globals["db_enabled"] = db.enabled

# C10 — the kill switch. Config, not code: the state is recorded, reversible, and
# persisted to disk so a restart does not silently re-arm a switch that was thrown.
STATE_FILE = Path(os.getenv("EVIDENCE_PERSIST_DIR", str(DATA))) / "state.json"


def _default_state() -> dict:
    return {
        "publication_suspended": False,
        "suspended_at": None,
        "suspended_reason": None,
        "suspension_log": [],
    }


def _load_state() -> dict:
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text())
            if isinstance(data, dict):
                return {**_default_state(), **data}
        except (json.JSONDecodeError, OSError):
            pass
    return _default_state()


def _persist_state() -> None:
    if db.enabled():
        if STATE["suspension_log"]:
            db.insert_publication(STATE["suspension_log"][-1])
        return
    STATE_FILE.write_text(json.dumps(STATE, indent=2) + "\n")


def _reload_publication() -> None:
    """Rebuild the kill switch from the publication ledger."""
    events = db.list_publication()
    STATE.clear()
    STATE.update(_default_state())
    STATE["suspension_log"] = events
    if events:
        last = events[-1]
        STATE["publication_suspended"] = bool(last["suspended"])
        STATE["suspended_reason"] = last.get("reason")
        STATE["suspended_at"] = last.get("at")


STATE = _load_state()


def load_records() -> dict:
    """Every record, for the register view."""
    return store.all_records()


def load_evidence(eid: str) -> dict | None:
    """Every evidence document."""
    return store.evidence(eid)


def assessments() -> list[dict]:
    """Score every record and return id to assessment."""
    return [assess(r, ANCHORS) for r in load_records().values()]


def _suspended_view(a: dict) -> dict:
    """What a suspended record serves: its identity, and the fact that it is withheld.

    F8's lesson is that a takedown withdraws *output* while the pipeline keeps running. A
    banner over a page that still prints the number would be the documented-but-unenforced
    control the failure register warns about, so the payload loses the verdict, the score,
    the dimension detail and the findings — not just the styling.
    """
    return {
        "counterparty": a["counterparty"],
        "legal_name": a["legal_name"],
        "jurisdiction": a["jurisdiction"],
        "sector": a["sector"],
        "tier": a.get("tier"),
        "dimensions": [],
        "overall_score": None,
        "coverage": None,
        "assessed_weight": 0,
        "total_weight": a["total_weight"],
        "verdict": "SUSPENDED",
        "verdict_reason": "publication suspended by the operator",
        "applied_rule": f"{ANCHOR_VERSION}:verdict=suspended;rule=kill_switch",
        "disqualifiers": [],
        "flags": [],
        "reviewed_dimensions": [],
        "review_state": "withheld",
        "suspended": True,
    }


def public_assessment(a: dict) -> dict:
    """The served shape of one assessment. Withholds everything but identity while suspended."""
    return _suspended_view(a) if STATE["publication_suspended"] else a


def public_assessments() -> list[dict]:
    return [public_assessment(a) for a in assessments()]


# ── auth (C9) ────────────────────────────────────────────────────────────────
ADMIN_KEY = os.getenv("EVIDENCE_ADMIN_KEY", "")


def require_admin(x_admin_key: str | None = Header(default=None)) -> None:
    """Demo-mode key check. An unconfigured server never treats a missing key as a match."""
    if not ADMIN_KEY:
        raise HTTPException(status_code=503, detail="EVIDENCE_ADMIN_KEY not configured")
    if not x_admin_key or x_admin_key != ADMIN_KEY:
        raise HTTPException(status_code=403, detail="Invalid or missing X-Admin-Key header")


def require_operator(request: Request, x_admin_key: str | None = Header(default=None)) -> dict | None:
    """Who is allowed to mutate.

    With Postgres, that is the signed-in operator. No operators configured is 503,
    the same fail-closed claim as a missing admin key. A missing session is 401.
    Without a database, the demo keeps the single admin key.
    """
    if db.enabled():
        if operators.count() == 0:
            raise HTTPException(status_code=503, detail="no operator configured")
        operator = operators.from_request(request)
        if not operator:
            raise HTTPException(status_code=401, detail="sign in required")
        return operator
    require_admin(x_admin_key)
    return None


# ── pages ────────────────────────────────────────────────────────────────────
@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    """The register. Shows every counterparty with its verdict, score and coverage."""
    rows = public_assessments()
    for r in rows:
        r["deletable"] = not store.is_fixture(r["counterparty"])
    order = {
        "SUSPENDED": 0, "REJECTED": 1, "PENDING_VERIFICATION": 2, "INDETERMINATE": 3,
        "HIGH_RISK": 4, "ENHANCED_DUE_DILIGENCE": 5, "MODERATE_RISK": 6, "LOW_RISK": 7,
    }
    rows.sort(key=lambda r: (order.get(r["verdict"], 9), r["legal_name"]))
    return templates.TemplateResponse(
        request, "index.html",
        {"rows": rows, "state": STATE, "anchor_version": ANCHOR_VERSION,
         "meanings": VERDICT_MEANINGS, "dims": ANCHORS["dimensions"]},
    )


@app.get("/guide", response_class=HTMLResponse)
def guide(request: Request):
    """The orientation page: what this measures, and how to read a record."""
    return templates.TemplateResponse(
        request, "guide.html",
        {"meanings": VERDICT_MEANINGS, "dims": ANCHORS["dimensions"],
         "anchor_version": ANCHOR_VERSION, "state": STATE,
         "disqualifiers": DISQUALIFIERS, "gate": gate.result()},
    )


@app.get("/c/{cid}", response_class=HTMLResponse)
def record_page(request: Request, cid: str):
    """One counterparty: dimensions with their anchors and sources, flags, review state, trace."""
    rec = load_records().get(cid)
    if not rec:
        raise HTTPException(404, "No such counterparty")
    a = public_assessment(assess(rec, ANCHORS))
    ids = [eid for d in a["dimensions"] for eid in d["sources"]]
    ids += [eid for c in rec.get("disqualifier_candidates", []) for eid in c["sources"]]
    return templates.TemplateResponse(
        request, "record.html",
        {
            "rec": rec, "a": a, "state": STATE, "anchor_version": ANCHOR_VERSION,
            "deletable": not store.is_fixture(cid),
            "evidence": {eid: load_evidence(eid) for eid in ids},
        },
    )


@app.get("/evidence/{eid}", response_class=HTMLResponse)
def evidence_page(request: Request, eid: str):
    """One evidence document with the provenance that admits it."""
    doc = load_evidence(eid)
    if not doc:
        raise HTTPException(404, "No such evidence document")
    return templates.TemplateResponse(request, "evidence.html", {"doc": doc})


@app.get("/controls", response_class=HTMLResponse)
def controls_page(request: Request):
    """The control set, each paired with the invariant it enforces."""
    return templates.TemplateResponse(request, "controls.html", controls_context())


@app.get("/failure-register", response_class=HTMLResponse)
def failure_register(request: Request):
    """The ten known failure modes, each with its mitigation and whether it is closed."""
    return templates.TemplateResponse(
        request, "failures.html",
        {"failures": FAILURES, "anchor_version": ANCHOR_VERSION},
    )


@app.get("/corrections", response_class=HTMLResponse)
def corrections(request: Request):
    """Every correction applied, newest first, each naming what changed and who changed it."""
    return templates.TemplateResponse(
        request, "corrections.html", {"entries": store.corrections()}
    )


@app.get("/review", response_class=HTMLResponse)
def review_page(request: Request):
    """The human-review queue: every field awaiting attestation and every finding awaiting a verifier."""
    return templates.TemplateResponse(
        request, "review.html",
        {"state": STATE, "anchor_version": ANCHOR_VERSION, "active": "review"},
    )


# ── api ──────────────────────────────────────────────────────────────────────
@app.get("/healthz")
def healthz():
    """Liveness. With a database configured, a failed ping is 503."""
    if db.enabled():
        try:
            db.ping()
        except Exception:
            raise HTTPException(status_code=503, detail="database unavailable")
    return {"ok": True, "database": db.enabled()}


@app.post("/api/login")
def login(payload: dict, response: Response):
    """Start an operator session. The demo path has no accounts."""
    if not db.enabled():
        raise HTTPException(status_code=404, detail="session auth is not configured")
    if operators.count() == 0:
        raise HTTPException(status_code=503, detail="no operator configured")
    email = ((payload or {}).get("email") or "").strip()
    password = (payload or {}).get("password") or ""
    operator = operators.authenticate(email, password)
    if not operator:
        raise HTTPException(status_code=401, detail="invalid email or password")
    token = operators.start_session(operator["id"])
    secure = os.getenv("EVIDENCE_COOKIE_SECURE", "").lower() in {"1", "true", "yes"}
    response.set_cookie(
        operators.COOKIE, token,
        httponly=True, samesite="lax", secure=secure,
        max_age=14 * 24 * 3600, path="/",
    )
    return {"operator": {"name": operator["name"], "email": operator["email"]}}


@app.post("/api/logout")
def logout(request: Request, response: Response):
    operators.end_session(request.cookies.get(operators.COOKIE, ""))
    response.delete_cookie(operators.COOKIE, path="/")
    return {"ok": True}


@app.get("/api/session")
def session(request: Request):
    """Who is signed in. The demo reports key mode and no operator."""
    if not db.enabled():
        return {"mode": "key", "operator": None}
    operator = operators.from_request(request)
    return {
        "mode": "session",
        "operator": (
            {"name": operator["name"], "email": operator["email"]} if operator else None
        ),
    }


@app.get("/api/anchor-version")
def api_anchor_version():
    """The rubric in force. A consumer can check which anchors produced a score."""
    return {"anchor_version": ANCHOR_VERSION}


@app.get("/api/counterparties")
def api_list():
    """List view of every counterparty: verdict, score, coverage, no dimension detail."""
    return {
        "anchor_version": ANCHOR_VERSION,
        "publication_suspended": STATE["publication_suspended"],
        "counterparties": public_assessments(),
    }


@app.get("/api/counterparty/{cid}")
def api_one(cid: str):
    """One counterparty, scored at request time from its stored dimensions."""
    rec = load_records().get(cid)
    if not rec:
        raise HTTPException(404, "No such counterparty")
    return public_assessment(assess(rec, ANCHORS))


@app.get("/api/coverage")
def api_coverage():
    """Aggregate coverage across the register — how much of it rests on real evidence."""
    recs = load_records()
    fields_total = fields_reviewed = candidates_attested = 0
    for rec in recs.values():
        review = rec.get("review", {})
        fields_total += len(ANCHORS["dimensions"])
        fields_reviewed += sum(
            1 for v in review.values() if v.get("state") == "human_reviewed"
        )
        if review and all(
            v.get("state") == "human_reviewed" for v in review.values()
        ):
            candidates_attested += 1
    return {
        "fields_total": fields_total,
        "fields_human_reviewed": fields_reviewed,
        "field_coverage": round(fields_reviewed / fields_total, 3) if fields_total else 0.0,
        "candidates_total": len(recs),
        "candidates_fully_attested": candidates_attested,
        "minimum_coverage_to_score": MIN_COVERAGE,
    }


@app.get("/api/gate")
def api_gate():
    """The regression gate: locked expectations within tolerance. The first thing a reviewer runs."""
    return {"gate": gate.result(), "anchors": gate.GOLDEN,
            "anchor_version": ANCHOR_VERSION}


@app.get("/api/review")
def api_review():
    """The human-review queue: every record with an unreviewed field or an unverified
    disqualifier, plus what each needs before it can be signed off.

    Empty while publication is suspended: the queue carries verdicts and findings (C10)."""
    suspended = STATE["publication_suspended"]
    items = []
    for rec in [] if suspended else load_records().values():
        a = assess(rec, ANCHORS)
        reviewed = set(a["reviewed_dimensions"])
        pending_fields = [
            {"dimension": dim, "label": meta["label"]}
            for dim, meta in ANCHORS["dimensions"].items()
            if dim not in reviewed
        ]
        pending_disqualifiers = [
            {"index": i, "class": c.get("class", ""), "basis": c.get("basis", "")}
            for i, c in enumerate(a["disqualifiers"] or [])
            if not c.get("verified_by")
        ]
        if pending_fields or pending_disqualifiers:
            items.append({
                "counterparty": a["counterparty"],
                "legal_name": a["legal_name"],
                "verdict": a["verdict"],
                "review_state": a["review_state"],
                "pending_fields": pending_fields,
                "pending_disqualifiers": pending_disqualifiers,
            })
    return {
        "publication_suspended": suspended,
        "items": items,
        "counts": {
            "records_pending": len(items),
            "pending_fields": sum(len(i["pending_fields"]) for i in items),
            "pending_verification": sum(1 for i in items if i["pending_disqualifiers"]),
        },
    }


@app.post("/api/attest/{cid}/{dimension}")
def attest(cid: str, dimension: str, payload: dict,
           operator: dict | None = Depends(require_operator)):
    """The human gate. Records a named attestation; refuses an unnamed one.

    With Postgres the name is the signed-in operator, and the write appends a
    record version plus a ledger row. The demo takes ``by`` and holds the
    attestation in the runtime overlay, leaving the fixture untouched.
    """
    if dimension not in ANCHORS["dimensions"]:
        raise HTTPException(404, "no such dimension")
    if operator:
        recorded = store.record_attestation(
            cid, dimension, operator["name"], operator["id"],
            note=(payload or {}).get("note"),
        )
        if recorded is None:
            raise HTTPException(404, "No such counterparty")
        a = assess(store.get(cid), ANCHORS)
        return {
            "status": "recorded",
            **recorded,
            "review_state": a["review_state"],
            "reviewed_dimensions": a["reviewed_dimensions"],
        }
    by = (payload or {}).get("by")
    if not by:
        raise HTTPException(422, "an attestation requires a named reviewer")
    rec = store.attest(cid, dimension, by)
    if rec is None:
        raise HTTPException(404, "No such counterparty")
    a = assess(rec, ANCHORS)
    return {
        "status": "recorded",
        "counterparty": cid,
        "dimension": dimension,
        "by": by,
        "review_state": a["review_state"],
        "reviewed_dimensions": a["reviewed_dimensions"],
        "note": "Held in the runtime overlay and dropped by reset(). The reference "
                "deployment appends a version and a ledger row instead.",
    }


@app.post("/api/suspend")
def suspend(payload: dict, operator: dict | None = Depends(require_operator)):
    """C10 — suspend publication. Recorded with a reason, a timestamp, and who decided."""
    STATE["publication_suspended"] = bool((payload or {}).get("suspended", True))
    STATE["suspended_at"] = (payload or {}).get("at")
    STATE["suspended_reason"] = (payload or {}).get("reason")
    STATE["suspension_log"].append(
        {
            "suspended": STATE["publication_suspended"],
            "reason": STATE["suspended_reason"],
            "at": STATE["suspended_at"],
            "actor": operator["name"] if operator else None,
        }
    )
    _persist_state()
    return {"publication_suspended": STATE["publication_suspended"]}


# ── operator console ─────────────────────────────────────────────────────────
# Running a counterparty mutates state, so these routes are gated like every other
# mutation. The console asks for the key once and keeps it in session storage.
@app.get("/admin", response_class=HTMLResponse)
def admin_page(request: Request):
    """The operator console. Running a counterparty mutates state, so the routes it calls are admin-gated."""
    return templates.TemplateResponse(
        request, "admin.html",
        {"specs": runner.SPECS,
         "stages": runner.STAGES, "labels": runner.STAGE_LABELS,
         "state": STATE, "anchor_version": ANCHOR_VERSION,
         "session_auth": db.enabled(),
         "live_available": llm.available(), "model": llm.DEFAULT_MODEL},
    )


@app.get("/api/admin/specs")
def admin_specs(operator: dict | None = Depends(require_operator)):
    """The run inputs plus which provider and model are actually live.

    Gated although it only reads: specs carry anchors and findings, which the public
    routes withhold while publication is suspended (C10)."""
    return {"specs": runner.SPECS, "stages": runner.STAGES, "labels": runner.STAGE_LABELS,
            "live_available": llm.available(), "provider": llm.provider(),
            "model": llm.DEFAULT_MODEL, "gate": gate.status()}


@app.get("/api/admin/jobs")
def admin_jobs(operator: dict | None = Depends(require_operator)):
    """Every job, newest first, with its stage events. Gated: jobs carry verdicts and scores."""
    return {"jobs": list(runner.JOBS.values())[::-1]}


@app.post("/api/admin/jobs")
def admin_create_job(payload: dict, operator: dict | None = Depends(require_operator)):
    """Queue a job. Mode defaults to replay unless a runtime spec is being run live.

    The actor is the signed-in operator when accounts are on. The request body
    does not get to choose that name.
    """
    spec_id = (payload or {}).get("spec_id")
    actor = operator["name"] if operator else ((payload or {}).get("actor") or "operator")
    try:
        job = runner.create_job(spec_id, actor)
    except KeyError:
        raise HTTPException(404, f"No such specification: {spec_id}")
    except gate.RubricDrift as e:
        # Fail closed: no run starts under a rubric nobody baselined.
        raise HTTPException(409, str(e))
    return job


@app.post("/api/admin/counterparties/{cid}/disqualifiers")
def admin_add_disqualifier(cid: str, payload: dict,
                           operator: dict | None = Depends(require_operator)):
    """C7 + C2 at the write path: a finding is admitted only with an official source.

    This is the only route that can make an assessment adverse, so it is where the tier
    rule has to live. A finding citing commentary is refused (422) with the cited classes
    named. One citing an official record but no verifier is admitted, and the record then
    renders PENDING_VERIFICATION. With a named verifier and a timestamp, it is enforceable.
    """
    rec = store.get(cid)
    if not rec:
        raise HTTPException(404, "No such counterparty")
    payload = payload or {}
    sources = [s for s in (payload.get("sources") or []) if isinstance(s, str)]
    evidence = {eid: store.evidence(eid) for eid in sources}
    verified_by = payload.get("verified_by") or None
    if operator:
        # A verifier is the person signed in. Another name does not stick.
        if verified_by and verified_by != operator["name"]:
            raise HTTPException(422, "verified_by must be the signed-in operator")
        if verified_by:
            verified_by = operator["name"]
    candidate = {
        "class": (payload.get("class") or "").strip(),
        "basis": (payload.get("basis") or "").strip(),
        "sources": sources,
        "verified_by": verified_by,
        "verified_at": payload.get("verified_at") or None,
    }
    problems = disqualifiers.validate_candidate(candidate, evidence)
    if problems:
        raise HTTPException(422, "; ".join(problems))
    updated = store.set_disqualifiers(
        cid, [*(rec.get("disqualifier_candidates") or []), candidate],
        actor=operator["name"] if operator else None,
    )
    a = assess(updated, ANCHORS)
    return {
        "counterparty": cid,
        "verdict": a["verdict"],
        "applied_rule": a["applied_rule"],
        "disqualifiers": a["disqualifiers"],
    }


@app.post("/api/admin/counterparties/{cid}/disqualifiers/{index}/verify")
def admin_verify_disqualifier(cid: str, index: int, payload: dict,
                              operator: dict | None = Depends(require_operator)):
    """C2: a named human confirms a disqualifier candidate, so it can take effect."""
    by = (payload or {}).get("by")
    if operator:
        # A verifier is the person signed in. Another name does not stick.
        if by and by != operator["name"]:
            raise HTTPException(422, "the verifier must be the signed-in operator")
        by = operator["name"]
    if not by:
        raise HTTPException(422, "verification requires a named reviewer")
    rec = store.verify_disqualifier(cid, index, by)
    if rec is None:
        raise HTTPException(404, "no such counterparty or disqualifier index")
    a = assess(rec, ANCHORS)
    return {"status": "verified", "counterparty": cid,
            "verdict": a["verdict"], "applied_rule": a["applied_rule"]}


@app.post("/api/admin/entities")
def admin_create_entity(payload: dict, operator: dict | None = Depends(require_operator)):
    """Add a counterparty and its evidence at runtime — the real-company path.

    Documents are supplied, not fetched: the demo makes no claim it cannot cite.
    """
    entity = (payload or {}).get("entity") or {}
    documents = (payload or {}).get("documents") or []
    research = bool((payload or {}).get("research"))
    if not entity.get("legal_name"):
        raise HTTPException(422, "entity.legal_name is required")
    if not documents and not research:
        raise HTTPException(422, "supply at least one document, or set research=true")
    try:
        spec = runner.create_spec(entity, documents, research=research)
    except ValueError as e:
        raise HTTPException(422, str(e))
    return spec


@app.delete("/api/admin/specs/{spec_id}")
def admin_delete_spec(spec_id: str, operator: dict | None = Depends(require_operator)):
    """Remove a runtime spec from the console. Fixture specs are not deletable."""
    if not runner.delete_spec(spec_id):
        raise HTTPException(404, "No such runtime spec (fixtures are not deletable)")
    return {"status": "deleted", "spec_id": spec_id}


@app.delete("/api/admin/counterparties/{cid}")
def admin_delete_counterparty(cid: str, operator: dict | None = Depends(require_operator)):
    """Remove a runtime counterparty. Fixtures are not deletable."""
    if not store.delete(cid, actor=operator["name"] if operator else None):
        raise HTTPException(404, "No such runtime counterparty (fixtures are not deletable)")
    return {"status": "deleted", "counterparty": cid}


@app.post("/api/admin/jobs/{job_id}/step")
def admin_step(job_id: str, operator: dict | None = Depends(require_operator)):
    """Advance a job by exactly one stage and return the event it produced."""
    try:
        return runner.step(job_id)
    except runner.JobBusy as e:
        raise HTTPException(409, str(e))
    except KeyError:
        raise HTTPException(404, f"No such job: {job_id}")


@app.post("/api/admin/reset")
def admin_reset(operator: dict | None = Depends(require_operator)):
    """Return the demo to its seeded state, clearing the persisted runtime delta."""
    runner.reset()
    return {"status": "reset", "counterparties": len(store.all_records())}


def controls_context() -> dict:
    """The control set, with the invariant each control enforces."""
    rows = assessments()
    cov = api_coverage()
    flag_count = sum(len(r["flags"]) for r in rows)
    high_flags = sum(
        1 for r in rows for f in r["flags"] if f.get("confidence") == "high"
    )
    return {
        "gate": gate.result(),
        "coverage": cov,
        "state": STATE,
        "anchor_version": ANCHOR_VERSION,
        "counts": {
            "counterparties": len(rows),
            "flags": flag_count,
            "high_flags": high_flags,
            "with_flags": sum(1 for r in rows if r["flags"]),
            "rejected": sum(1 for r in rows if r["verdict"] == "REJECTED"),
            "pending": sum(1 for r in rows if r["verdict"] == "PENDING_VERIFICATION"),
            "indeterminate": sum(1 for r in rows if r["verdict"] == "INDETERMINATE"),
        },
    }


_fr = BASE / "data" / "failure_register.json"
FAILURES = json.loads(_fr.read_text()) if _fr.exists() else []
