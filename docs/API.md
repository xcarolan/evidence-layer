# HTTP API

**Purpose.** The surface: every route, what it takes, what it returns, and what it refuses.
It covers authentication, error codes and worked examples. It does **not** explain why the
pipeline is shaped as it is — `ARCHITECTURE.md` does — and it does not define the payload
shapes in full; `DATA_MODEL.md` does.

Two surfaces: HTML pages for a human, JSON for a program. Eight pages, thirteen API routes.

Authentication: routes marked **admin** require `X-Admin-Key` equal to `EVIDENCE_ADMIN_KEY`.
If that variable is unset the route returns **503** rather than treating a missing key as a
match. A wrong or missing key returns **403**.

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
| `/admin` | the operator console — add a counterparty, run the stages |

## API

| Method | Path | Auth | Returns |
|---|---|---|---|
| GET | `/api/anchor-version` | — | `{version, dimensions}` — the rubric in force |
| GET | `/api/counterparties` | — | `{counterparties: [...]}` — list view |
| GET | `/api/counterparty/{cid}` | — | one counterparty with scored dimensions |
| GET | `/api/coverage` | — | coverage statistics across the register |
| GET | `/api/gate` | — | the regression gate result (see below) |
| POST | `/api/attest/{cid}/{dimension}` | admin | record a human attestation on one field |
| POST | `/api/suspend` | admin | flip the kill switch |
| GET | `/admin` | — | the console page |
| GET | `/api/admin/specs` | — | `{specs, stages, labels, live_available, provider, model}` |
| GET | `/api/admin/jobs` | — | `{jobs: [...]}` newest first |
| POST | `/api/admin/jobs` | admin | create a job: `{spec_id, mode?}` |
| POST | `/api/admin/entities` | admin | create a counterparty: `{entity, documents?, research?}` |
| POST | `/api/admin/jobs/{job_id}/step` | admin | advance one stage: `{job, event, done}` |
| POST | `/api/admin/reset` | admin | return the demo to its seeded state |

## The gate

`GET /api/gate` is the regression check a reviewer can run first. Two locked expectations
with a tolerance of ±0.3:

```json
{
  "anchor_version": "anchor-v1.5",
  "checks": [
    {"id": "CP-0001", "expected": 9.79, "actual": 9.79, "tolerance": 0.3, "ok": true},
    {"id": "CP-0002", "expected": 7.50, "actual": 7.50, "tolerance": 0.3, "ok": true}
  ],
  "ok": true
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

The document `title` may carry its evidence class after a pipe: `Title | evidence-class`.
That class is what the rubric checks coverage against. A document left `unclassified`
satisfies no dimension.

## Errors

| Code | Meaning |
|---|---|
| 403 | missing or invalid `X-Admin-Key` |
| 404 | unknown spec, job or counterparty |
| 422 | rejected input — no legal name, no documents and no `research`, or a property error |
| 503 | `EVIDENCE_ADMIN_KEY` not configured on the server |

A **failed job** is not an HTTP error. `step` returns 200 with
`{"job": {"status": "failed"}, "event": {"ok": false, "detail": "..."}, "done": true}` —
the failure is in the record, where a reviewer can see it.
