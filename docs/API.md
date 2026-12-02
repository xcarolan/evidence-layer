# HTTP API

**Purpose.** The surface: every route, what it takes, what it returns, and what it refuses.
It covers authentication, error codes and worked examples. It does **not** explain why the
pipeline is shaped as it is — `ARCHITECTURE.md` does — and it does not define the payload
shapes in full; `DATA_MODEL.md` does.

Two surfaces: HTML pages for a human, JSON for a program. Nine pages. The JSON routes are listed below.

Authentication has two modes. Without `DATABASE_URL`, routes marked **admin** require
`X-Admin-Key` equal to `EVIDENCE_ADMIN_KEY`. If that variable is unset the route returns
**503** rather than treating a missing key as a match. A wrong or missing key returns **403**.

With `DATABASE_URL`, the same routes require a signed-in operator (`POST /api/login`,
cookie `evidence_session`). No operator configured is **503**. A missing session is **401**.
The request body does not choose the actor, the reviewer, or the verifier — those names
are the signed-in operator. `GET /healthz` is open and checks the database.

## Pages

| Path | What it shows |
|---|---|
| `/` | the register: every counterparty with verdict, score, coverage |
| `/guide` | what the demo measures and how to read it — start here |
| `/c/{cid}` | one counterparty: dimensions, sources, flags, review state, trace |
| `/evidence/{eid}` | one evidence document with its provenance |
| `/controls` | the control set, each with what enforces it |
| `/failure-register` | the ten failure modes, each with its mitigation and status |
| `/corrections` | every correction, newest first |
| `/review` | the queue of unattested fields and unverified findings |
| `/admin` | the operator console — add a counterparty, run the stages |

## API

| Method | Path | Auth | Returns |
|---|---|---|---|
| GET | `/healthz` | — | `{ok, database}` — 503 when the configured database does not answer |
| POST | `/api/login` | — | start a session when `DATABASE_URL` is set; 404 on the demo path |
| POST | `/api/logout` | — | end the session |
| GET | `/api/session` | — | `{mode, operator}` |
| GET | `/api/anchor-version` | — | `{version, dimensions}` — the rubric in force |
| GET | `/api/counterparties` | — | `{counterparties: [...]}` — list view |
| GET | `/api/counterparty/{cid}` | — | one counterparty with scored dimensions |
| GET | `/api/coverage` | — | coverage statistics across the register |
| GET | `/api/gate` | — | the regression gate result (see below) |
| GET | `/api/review` | — | `{publication_suspended, items, counts}` — everything awaiting a human; empty while suspended |
| POST | `/api/attest/{cid}/{dimension}` | admin | record a human attestation on one field |
| POST | `/api/suspend` | admin | flip the kill switch |
| GET | `/admin` | — | the console page |
| GET | `/api/admin/specs` | admin | `{specs, stages, labels, live_available, provider, model}` |
| GET | `/api/admin/jobs` | admin | `{jobs: [...]}` newest first |
| POST | `/api/admin/jobs` | admin | create a job: `{spec_id}`. `actor` in the body is ignored when a session is in force |
| POST | `/api/admin/entities` | admin | create a counterparty: `{entity, documents?, research?}` |
| POST | `/api/admin/counterparties/{cid}/disqualifiers` | admin | write a finding: `{class, basis, sources, verified_by?, verified_at?}` — 422 without an official record |
| POST | `/api/admin/counterparties/{cid}/disqualifiers/{index}/verify` | admin | name a verifier on a finding: `{by}`; the signed-in operator when a session is in force |
| DELETE | `/api/admin/specs/{spec_id}` | admin | delete a runtime spec; fixtures are refused (404) |
| DELETE | `/api/admin/counterparties/{cid}` | admin | delete a runtime record; fixtures are refused (404) |
| POST | `/api/admin/jobs/{job_id}/step` | admin | advance one stage: `{job, event, done}`. 409 if a step of this job is already running |
| POST | `/api/admin/reset` | admin | return the demo to its seeded state |

## The gate

`GET /api/gate` is the regression check a reviewer can run first, and `scripts/gate.py` runs
the same function in CI. Two conditions must both hold: two locked expectations reproduce inside
±0.3, and the rubric on disk carries the hash recorded in `data/gate_baseline.json`.

```json
{
  "gate": {
    "passed": true,
    "checked_at": "2026-11-30T21:14:05+00:00",
    "anchors": [
      {"counterparty": "CP-0001", "expected": 9.79, "actual": 9.79, "tolerance": 0.3, "passed": true},
      {"counterparty": "CP-0002", "expected": 7.5, "actual": 7.5, "tolerance": 0.3, "passed": true}
    ],
    "config": {
      "rubric_sha": "e167070905a1ac0a…", "anchor_version": "anchor-v1.6",
      "prompt_version": "prompt-…", "validator_prompt_version": "watson-…", "model": "…"
    },
    "drift": []
  },
  "anchors": {"CP-0001": [9.79, 0.3], "CP-0002": [7.5, 0.3]},
  "anchor_version": "anchor-v1.6"
}
```

## Running a counterparty

Three steps, each a separate request. The stage names are in `STAGES`; call `step` until
`done` is true.

```bash
KEY=...        # EVIDENCE_ADMIN_KEY
BASE=http://127.0.0.1:8080

# 1. create a counterparty — documents supplied by the operator
curl -s -X POST $BASE/api/admin/entities \
  -H "X-Admin-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"entity":{"legal_name":"Example Ltd","jurisdiction":"GB"},
       "documents":[{"title":"Audited accounts FY2025 | audited_accounts",
                     "body":"Unqualified opinion..."}]}'

# 1b. or let Sherlock find the evidence
curl -s -X POST $BASE/api/admin/entities \
  -H "X-Admin-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"entity":{"legal_name":"Example Inc","jurisdiction":"US"},"research":true}'

# 2. create the job
curl -s -X POST $BASE/api/admin/jobs \
  -H "X-Admin-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"spec_id":"SPEC-AB12CD"}'

# 3. advance through the six stages
curl -s -X POST $BASE/api/admin/jobs/JOB-1a2b3c4d/step -H "X-Admin-Key: $KEY"
```

## Writing a finding (C7 + C2)

This is the only path that can make an assessment adverse, so it is where the source-tier rule
lives. A `sanctioned_entity` finding must cite an official screening or register document — a
news article is refused with **422** naming the classes it saw. An admissible finding is stored
with its verifier fields, and the verdict follows from them:

```bash
# refused: EV-1009 is adverse media, not an official sanctions record
curl -s -X POST $BASE/api/admin/counterparties/CP-0001/disqualifiers \
  -H "X-Admin-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"class":"sanctioned_entity","basis":"reads as sanctioned","sources":["EV-1009"]}'
# → 422 {"detail": "class 'sanctioned_entity' requires an official record (...)"}

# admitted, unverified → the record renders PENDING_VERIFICATION, never REJECTED
curl -s -X POST $BASE/api/admin/counterparties/CP-0001/disqualifiers \
  -H "X-Admin-Key: $KEY" -H 'Content-Type: application/json' \
  -d '{"class":"sanctioned_entity","basis":"Match confirmed by date and address.",
                         "sources":["EV-1010"]}'

# admitted and verified → enforceable (REJECTED); verified_at is required with a name
```

The document `title` may carry its evidence class after a pipe: `Title | evidence-class`.
That class is what the rubric checks coverage against. A document left `unclassified`
satisfies no dimension.

## Errors

| Code | Meaning |
|---|---|
| 403 | missing or invalid `X-Admin-Key` |
| 404 | unknown spec, job or counterparty |
| 409 | the rubric does not match the recorded baseline — re-baseline before running |
| 422 | rejected input — no legal name, no documents and no `research`, a finding without an official record, or a property error |
| 503 | `EVIDENCE_ADMIN_KEY` not configured on the server |

A **failed job** is not an HTTP error. `step` returns 200 with
`{"job": {"status": "failed"}, "event": {"ok": false, "detail": "..."}, "done": true}` —
the failure is in the record, where a reviewer can see it.

## While publication is suspended

`POST /api/suspend {"suspended": true, "reason": "..."}` withholds served output. Every
counterparty comes back with `verdict: "SUSPENDED"`, `overall_score: null`, and empty
`dimensions`, `flags` and `disqualifiers`; the record page and the register show the withholding
notice instead. `/api/review` returns an empty queue. `/api/coverage`, `/controls` and `/api/gate` keep reporting real figures — the
pipeline keeps running behind the switch, which is the point of having one.
