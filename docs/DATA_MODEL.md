# Data model

**Purpose.** Every shape the system stores or serves, verbatim from the code, plus what each
source *adds* to a shape. It covers the rubric, specs, evidence, records, jobs and the enums
they use. It does **not** cover scoring arithmetic or verdict precedence — those are in
`ARCHITECTURE.md` §7 — and it is not a migration guide, because there is no database.

Everything is JSON on disk or in memory. No database, no migrations.

The seeded fixtures under `data/` are read-only and reproducible. The runtime delta — records
and evidence added from the console, plus the corrections log — is persisted to
`data/runtime.json`, and the kill-switch decision to `data/state.json` (both gitignored). Jobs
and specs are in memory only and do not survive a restart.

## `data/anchors.json` — the rubric

The scoring vocabulary. Shares are integers −2..+2; `requires` declares which evidence
classes can satisfy the dimension.

```json
{
  "version": "anchor-v1.5",
  "notes": "Each dimension declares the evidence classes that can satisfy it...",
  "dimensions": {
    "financial_stability": {
      "weight": 3,
      "requires": ["financial_statements", "audited_accounts", "credit_report"],
      "anchors": {
        "-2": "Insolvent, in administration, or audit opinion withdrawn",
        "0":  "Mixed financial signals — some headroom, but a qualifying concern...",
        "1":  "Clean going-concern basis; no covenant breach; adequate headroom",
        "2":  "Clean opinion, improving margins, headroom above sector median"
      }
    }
  }
}
```

Two rules the file must obey, both tested:

- **`0` means a middling assessment of evidence you have**, never "no data". Absence is
  expressed as `null`, and `null` is the only value excluded from coverage.
- **`version` is read by `scoring.ANCHOR_VERSION` at import.** Do not hardcode it anywhere
  else; it feeds every `applied_rule` string.

## `data/specs.json` — the run inputs (fixtures)

The three specs shipped with the demo. `dimensions[*].score` is the *recorded* anchor used
in replay mode; `sources` are evidence IDs.

```json
{
  "id": "SPEC-02",
  "legal_name": "Kestrel ...",
  "jurisdiction": "GB",
  "registration": "SYN-GB-...",
  "sector": "...",
  "tier": "T2_STANDARD",
  "dimensions": {
    "financial_stability": {"score": 1, "confidence": "medium",
                            "summary": "...", "sources": ["EV-1003"], "no_evidence": false}
  },
  "disqualifier_candidates": [
    {"class": "beneficial_ownership_obscured", "confidence": "high",
     "summary": "...", "verified_by": null}
  ]
}
```

A **runtime** spec (`runner.create_spec`) has the same shape plus:

| Field | Meaning |
|---|---|
| `live` | `true` — created by an operator or researcher, not shipped |
| `research` | `true` — Sherlock should go and find the evidence |
| `document_ids` | evidence IDs attached to this run |

## Evidence documents

A fixture (`data/evidence/EV-1001.json`) has six fields:

```json
{"id": "EV-1001", "title": "...", "issuer": "...", "date": "2025-11-30",
 "kind": "audited_accounts", "body": "..."}
```

Additions by source — **a record never claims more provenance than it has**:

| Added by | Fields |
|---|---|
| Sherlock (web) | `url`, `retrieved_at`, `sha256` (16 chars), `classification_reason` |
| Registry | `url`, `date`, `derived` (`true` = computed view, `false` = points at the real filing), sometimes `method` |
| Operator | `kind` declared explicitly; unclassified documents satisfy nothing |

`kind` is the pivot: it decides coverage. Values in use: `financial_statements`,
`audited_accounts`, `credit_report`, `sanctions_screening`, `adverse_media_search`,
`attestation`, `security_assessment`, `certification_portal`, `ownership_filing`,
`continuity_plan`, `sla_terms`, `service_contract`, plus `registry_extract` (identity only)
and `unclassified`.

## Records — what a run produces

Stored shape (`data/counterparties/*.json`, and what `store.add()` takes):

```json
{
  "id": "CP-0011",
  "counterparty": "...", "legal_name": "...", "jurisdiction": "GB",
  "registration": "...", "sector": "...", "onboarded": "2026-11-30",
  "tier": "T2_STANDARD",
  "dimensions": {
    "financial_stability": {
      "score": 1, "confidence": "medium", "summary": "...",
      "sources": ["EV-R63251"], "no_evidence": false,
      "producer_score": 1,            // present only when Watson downgraded
      "validator_verdict": "unsupported"
    }
  },
  "validator_flags": [ {"dimension": "...", "type": "...", "confidence": "...", "summary": "..."} ],
  "disqualifier_candidates": [ {"class": "...", "verified_by": null} ],
  "review": { "financial_stability": {"state": "pending_review", "verified_by": null, "at": null} },
  "trace": {"run_id": "RUN-JOB-...", "trace_id": "...", "model": "...",
            "prompt_version": "policy_v7", "cost_usd": 0.0231,
            "started_at": "...", "mode": "live", "prompt_hash": "b141a9ec332d1325"},
  "corrections": []
}
```

`review[*].state` is one of `pending_review`, `human_reviewed`, `system_no_flags_raised`,
`auto_applied_only`.

## The API view

`GET /api/counterparty/{cid}` reshapes the record for display — dimensions become a list
with resolved labels and anchors:

```json
{
  "dimension": "financial_stability", "label": "Financial stability",
  "score": 1, "weight": 3, "scaled": 7.5,
  "anchor_text": "Clean going-concern basis; no covenant breach; adequate headroom",
  "sources": ["EV-R63251"],
  "applied_rule": "anchor-v1.5:dimension=financial_stability;anchor=1;weight=3;evidence=1",
  "evidence_ok": true, "confidence": "medium", "summary": "..."
}
```

Plus `coverage`, `overall_score`, `assessed_weight`, `total_weight`, `verdict`,
`verdict_reason`, `applied_rule`, `review_state`, `reviewed_dimensions`, `flags`,
`disqualifiers`.

## Jobs and events

A job (`runner.JOBS`) carries one row per stage attempt:

```json
{
  "id": "JOB-f1e5aca6", "spec_id": "SPEC-571C97", "legal_name": "Arva AI",
  "actor": "operator", "mode": "live",
  "stage_index": 3, "status": "running",        // queued | running | complete | failed
  "events": [
    {"stage": "research", "label": "...", "detail": "12 classes · 11 pages read · 2 admitted",
     "ok": true, "at": "2026-12-01T07:4:12+00:00", "sources": ["EV-R63251"]}
  ],
  "record_id": null, "verdict": null, "score": null,
  "proposal": {"model": "...", "attempts": 1, "prompt_hash": "...",
               "input_tokens": 3039, "output_tokens": 360, "cost_usd": 0.0153},
  "validation": {"model": "...", "cost_usd": 0.009, "upheld": ["..."] , "downgraded": ["..."]},
  "research": {"gaps": [{"class": "...", "note": "..."}], "searched": [...], "documents": 3},
  "created_at": "..."
}
```

`research`, `proposal` and `validation` are present only for live runs. In replay, `events`
carry `anchors` or `flags` instead. `cost_usd` is a measured number from OpenRouter, or
`null` on a provider that does not report cost — never an estimate.

## Verdicts

| Verdict | Set when |
|---|---|
| `REJECTED` | a disqualifier has `verified_by` — a named human |
| `PENDING_VERIFICATION` | a disqualifier exists without a verifier |
| `INDETERMINATE` | weighted coverage < 60% |
| `LOW_RISK` / `MODERATE_RISK` / `HIGH_RISK` | score bands, above the coverage floor |

`verdict_reason` and `applied_rule` are always populated; `applied_rule` is the audit string
naming the rubric version and the exact rule that fired.
