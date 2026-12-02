# Architecture

**Purpose.** Answers one question: *how does a finding on a record get to be a number, and
what stops it?* It covers the pipeline, the two agents, the control boundaries and the
configuration. It does **not** cover the HTTP surface (see `API.md`) or the stored shapes
(see `DATA_MODEL.md`), and it is not a tutorial — read `README.md` first.

## 1. What this system is

A working reference implementation of an **auditable assessment pipeline**. It takes a
counterparty, gathers evidence about it, asks a model to place each finding against a fixed
rubric, has a second model attack those findings, and then computes a score and verdict in
code — or refuses to compute one.

The point is not the score. The point is that every number on a record can be traced to a
document, a rule, and a decision, and that the pipeline declines to produce a number when
it cannot.

## 2. The claim it is built to support

> A regulated buyer can verify how a verdict was reached, and the system fails closed when
> it cannot.

Everything below exists to make that sentence true rather than aspirational.

## 3. Request flow

```
                    ┌──────────────────────────────────────────────────┐
  POST /api/admin/  │  runner.create_spec(entity, documents, research)  │
      entities  ───▶│  → spec (dimensions, document_ids, research flag) │
                    └──────────────────────────────────────────────────┘
                                        │
                     POST /api/admin/jobs  → job (mode: replay | live)
                                        │
        POST /api/admin/jobs/{id}/step  (called once per stage)
                                        ▼
  ┌──────────────────────────────────────────────────────────────────────────┐
  │ research  →  propose  →  validate  →  compute  →  review  →  publish     │
  │  Sherlock      Sherlock     Watson      code       code       code       │
  └──────────────────────────────────────────────────────────────────────────┘
                                        │
                                        ▼
                        store.add(record)  →  /c/{id}
```

One stage per request. The UI walks the stages so the pipeline is observable while it runs,
and a test can walk the same path deterministically without sleeping.

## 4. The six stages

| # | Stage | Runs | Reads | Writes | Can fail the job |
|---|---|---|---|---|---|
| 1 | `research` | Sherlock | entity, rubric | evidence rows + `spec.document_ids` | yes — research requested in replay mode, or with no search provider |
| 2 | `propose` | Sherlock | evidence, rubric | `spec.dimensions[*].score/summary/sources` (facts, for a mechanical dimension) | yes — proposal refused twice |
| 3 | `validate` | Watson | proposal + cited evidence | one re-anchor, then `score = null` on any anchor still refused | yes — validator cannot run |
| 4 | `compute` | code | surviving anchors | score, coverage, verdict | no — it always produces a verdict |
| 5 | `review` | code | dimensions | review queue rows | no |
| 6 | `publish` | code | everything | the record | yes — a live run with no bound registration number |

**Stage 3 runs before stage 4 deliberately.** Validation must be able to stop an anchor
before code turns it into a number. An earlier build had it after `compute`, which meant a
refused finding had already been scored — `test_validation_runs_before_scoring` pins this.

A job whose spec has been deleted fails at its next step, whatever the stage.

## 5. Two agents, one job each

The system has a **producer** and a **checker**, and they are not the same call.

**Sherlock** (`llm.propose`) chooses an anchor per dimension and must cite evidence for it.
It sees only the evidence for the dimensions it is asked about.

**Watson** (`llm.validate_proposal`) receives the producer's anchor, its reasoning and its
citations, and is prompted adversarially — *"your job is to try to break them"*. It returns
`confirmed`, `unsupported` or `insufficient`.

**Re-anchor.** A refused dimension is not nulled at once. `llm.propose` is called again for the
refused dimensions only, with Watson's reasons as feedback, and Watson then checks the result.
There is one round. A dimension still refused, or one that could not be re-checked, is set to
`null`. `producer_score` retains the last anchor proposed, which after a re-anchor is the second
one. The job records which dimensions were re-anchored, and both rounds count toward its cost.

**Silence is not confirmation.** Every dimension that makes a claim needs a verdict. One that is
missing from Watson's reply, or answered in the wrong shape, is treated as `insufficient`. A
refusal on the second pass also withdraws a confirmation given on the first.

This split exists because it caught a real defect. With one model call, a vendor's
"no adverse media found" was scored as a *positive* sanctions anchor — nobody had screened
them, and absence of evidence became evidence of absence. The same bundle scored `null`
for one company and `+1` for a structurally identical one. A second, adversarial pass
refused it.

Rules encoded in Watson's prompt (`data/prompts/watson.md`):

- absence of a negative finding is not a positive finding
- a vendor's claim about itself is evidence of the claim, not of the fact
- judge the evidence text, not the confidence of the summary

A validator that cannot run on the first pass **fails the job**. Silently passing an unvalidated
proposal is the worst available outcome.

**Prompts are files.** `data/prompts/producer.md`, `watson.md` and `classifier.md` are read at
startup. The trace records `prompt_version` and `validator_prompt_version`, each derived from the
prompt text. The classifier prompt has no version on the record.

**A mechanical dimension changes what is asked, not who decides.** `data_protection` is not
anchored by either agent: the model supplies affirmative facts and
`scoring.data_protection_v1` applies the rubric's procedure. Watson still receives the claimed
facts and the evidence cited for them, and a refusal clears the facts — so the adversarial pass
survives the change of shape rather than being skipped because no anchor was supplied.

**Nothing the model says about a mechanical dimension can carry a number.** `llm._validate`
refuses a proposal that puts a score on it. The fence is that the digit is not the model's to
supply at all — not that it happens to agree with the procedure.

## 6. Evidence: classes, requirements, coverage

Every dimension declares the evidence classes that can satisfy it (`data/anchors.json`):

| Dimension | Weight | Requires |
|---|---|---|
| `financial_stability` | 3 | `financial_statements`, `audited_accounts`, `credit_report` |
| `sanctions_adverse_media` | 4 | `sanctions_screening`, `adverse_media_search` |
| `data_protection` | 2 | `attestation`, `security_assessment`, `certification_portal` |
| `ownership_transparency` | 2 | `ownership_filing` |
| `operational_resilience` | 1 | `continuity_plan`, `sla_terms`, `service_contract` |

**Coverage is computed in code, before the model is called** (`llm.coverage`). A dimension
with no qualifying evidence is never put to the model — it is set to `null` with the
requirement named. The model cannot assert a basis it was never given.

`registry_extract` (a register entry: name, number, status) is **identity** evidence. It is
searched and recorded, and satisfies no scored dimension, because knowing a company exists
says nothing about its finances, controls or owners. `researcher.IDENTITY_CLASSES`.

**Identity.** The classifier is told the subject entity's name and jurisdiction, and a web page it
marks `subject: false` is dropped before it can become evidence. This is name-level only: it is a
model judgement, it does not match a registration number, and a label that omits `subject` is
treated as being about the subject.

Evidence arrives three ways, and each document keeps its provenance:

| Source | `method` | `derived` | Notes |
|---|---|---|---|
| Fixtures (`data/evidence/`) | — | — | replay mode |
| Operator paste (`/admin`) | — | — | class declared by the operator as `Title \| class` |
| Sherlock web (`researcher.py`) | — | — | URL, retrieval date, content hash |
| SEC EDGAR (`registries.py`) | — | `true`/`false` | filings link to the real document |
| Companies House | — | `true` | register, PSC, accounts history |
| NZ Companies Register | `nzbn-api` / `public-register-html` | `true` | HTML fallback is labelled as such |

`data_protection` is **mechanical**: its anchor is computed from affirmative facts — breach
state, attestation currency, an audit in the cycle — by a procedure in `scoring.py`. The facts
are affirmative-only (absent means unknown, never clean), and a fact set that reaches no
documented anchor is refused rather than invented.

## 7. The scoring boundary

`scoring.assess(record, anchors)` is pure and deterministic. Anchors are integers −2..+2;
each maps to a 0–10 scale; the total is the weighted mean over dimensions that carry
evidence. Nothing in scoring consults a model.

`publish_score` rounds to the published precision without letting the rounding cross a band
floor. With the current five dimensions and weights 3/4/2/2/1 the reachable grid never lands in
a floor's last 0.005, so this is insurance for §11 rather than a fix — the test says so too.

Verdict precedence, in order:

1. **REJECTED** — a disqualifier whose `verified_by` is set. A human named them; the machine
   does not reject.
2. **PENDING_VERIFICATION** — a disqualifier exists with no verifier. Fail-closed: a machine
   finding cannot end an assessment.
3. **INDETERMINATE** — weighted coverage below `MIN_COVERAGE` (60%). No number is published.
4. Otherwise a score band → `LOW_RISK` / `MODERATE_RISK` / `HIGH_RISK`.

Every record carries `applied_rule`, e.g.
`anchor-v1.6:verdict=indeterminate;rule=insufficient_coverage;coverage=0.17`.

## 8. Determinism boundary

| Layer | Deterministic | Notes |
|---|---|---|
| scoring, coverage, gate, precedence | **yes** | pure functions, pinned by golden anchors |
| replay mode | **yes** | recorded anchors, no network, no model |
| Sherlock's search + fetch | no | the web changes |
| Sherlock's classifier | no | model judgement, bounded vocabulary, reason recorded |
| Sherlock's proposal | no | model judgement |
| Watson | best-effort | temperature 0 + fixed seed pins the sampler; still model judgement |
| mechanical dimension (facts → anchor) | **yes** | pure procedure, pinned by a fixture-migration test |

The reproducibility claim applies to the *control layer*, not to retrieval or inference.
In a live run, `financial_stability` anchor 2 is refused unless a `sector_median` document is cited. Research does not gather that class, so it has to be supplied. This rule is in `llm.py`, not the rubric, so the gate baseline does not cover it.\n\nWatson is pinned with temperature 0 and a fixed seed (`EVIDENCE_SEED`), which makes the validator reproducible
*best-effort* — a provider can still route to a different backend, so the pin is an input to measurement, not a
guarantee. `EVIDENCE_PROVIDER=replay` (the default with no key) makes the whole run deterministic.

## 9. Module contracts

| Module | Lines | Responsibility | Must not |
|---|---|---|---|
| `store.py` | 346 | records + evidence from fixtures; JSON snapshot or Postgres versions; review and finding overlays; delete | overwrite a fixture |
| `db.py` | 336 | Postgres connections, record versions, jobs, specs, sessions | update an old record version in place |
| `operators.py` | 96 | accounts, password hashing, session cookie | ship a default account |
| `scoring.py` | 350 | anchors → score → verdict; mechanical procedures; band-floor guard; the pure core | call a model |
| `llm.py` | 431 | provider transport, prompt loading and versioning, citation fence, proposal validation, Watson, sampler pinning | decide coverage |
| `disqualifiers.py` | 68 | C7: which evidence classes can carry a finding, enforced at the write path | admit a finding with no official record |
| `gate.py` | 116 | rubric fingerprint, recorded baseline, refuse a run under an unbaselined rubric | let a drifted rubric start a run |
| `researcher.py` | 240 | discovery plan, fetch, classify, identity check, gap reporting | admit a page it could not read |
| `registries.py` | 513 | EDGAR, Companies House, NZBN/Companies Register | substitute a search result for a register entry |
| `runner.py` | 635 | stage sequencing, coverage gating, re-anchor, downgrade on refusal, registration binding, run gate | let a stage silently pass |
| `main.py` | 759 | HTTP surface and pages, evidence markdown, auth, review queue, delete and disqualifier routes, kill-switch enforcement | hold business rules |

## 10. Invariants

The rules that must never break. Each names the test that pins it — an invariant with no
test is a wish, not a guarantee.

| # | Invariant | Pinned by |
|---|---|---|
| 1 | A model may cite only evidence IDs it was given | `test_a_proposal_citing_unknown_evidence_is_refused` |
| 2 | A score with no source is refused; `null` is always permitted | `test_a_score_with_no_source_is_refused`, `test_score_without_sources_is_refused` |
| 3 | A dimension with no qualifying evidence is never put to the model | `test_propose_is_never_asked_about_an_unqualified_dimension`, `test_no_qualifying_evidence_means_no_model_call` |
| 4 | An anchor Watson does not confirm, after one re-anchor, becomes `null`, never a number | `test_watson_downgrades_an_anchor_it_cannot_confirm`, `test_refused_anchor_is_reanchored_to_a_supportable_score`, `test_a_dimension_watson_does_not_answer_for_is_not_published` |
| 5 | A validator that cannot run fails the job | `test_a_validator_that_cannot_run_fails_the_job` |
| 6 | A disqualifier cannot reject without a named human verifier | `test_unverified_disqualifier_cannot_produce_a_reject`, `test_verified_disqualifier_overrides_a_good_score` |
| 7 | Below 60% weighted coverage, no score is published | `test_low_coverage_is_indeterminate_not_zero`, `test_indeterminate_publishes_no_number` |
| 8 | `cost_usd` is measured from the provider, never assumed | `test_cost_comes_from_the_provider_not_from_a_guess` |
| 9 | Tests never touch the network or spend money | `conftest.py` scrubs provider keys; `test_no_key_means_replay_not_a_failed_call` |
| 10 | Coverage never comes from a model's opinion of what it had | `test_coverage_is_computed_from_document_class_not_model_opinion` |
| 11 | A page that could not be fetched is not evidence | `test_an_unreadable_page_is_not_evidence` |
| 12 | The rubric version is read from the rubric file, not hardcoded | `test_anchor_version_is_read_from_the_rubric_file` |
| 13 | A mechanical dimension's anchor comes from the facts procedure, not a recorded score | `test_a_recorded_anchor_cannot_override_the_procedure`, `test_fixture_facts_reproduce_every_recorded_anchor` |
| 14 | A finding whose class needs an official record cannot be written without one | `test_a_finding_sourced_to_commentary_is_refused`, `test_every_disqualifier_in_the_corpus_is_admissible_under_c7` |
| 15 | A suspended switch withholds served output, not just the styling | `test_publication_suspension_withholds_served_output` |
| 16 | No run starts under a rubric the recorded baseline does not match | `test_a_run_is_refused_when_the_rubric_drifted` |
| 17 | The prompt version in a trace is derived from the prompt text | `test_the_prompt_version_moves_when_the_prompt_does`, `test_the_trace_names_the_prompt_and_rubric_it_ran_under` |
| 18 | A page about a different entity is not evidence | `test_a_page_about_a_different_entity_is_not_evidence` |
| 19 | The review queue is withheld while publication is suspended | `test_review_queue_is_withheld_while_suspended` |

Two invariants are enforced by construction rather than by a test of their own: that
`research` never claims retrieval it did not perform (a live run that did not ask for research
says none was performed), and that a stage cannot silently pass (every stage either returns an event or
fails the job).

## 11. Extension points

**A new registry** — add a `*_documents(name)` function to `registries.py` returning
`({documents}, gap_reason)`; documents need `title, issuer, date, url, kind, derived, body`.
Wire it in `primary_sources()` behind a jurisdiction check. Sherlock will skip web searches
for classes it already satisfied.

**A new dimension** — add it to `data/anchors.json` with `weight`, `anchors` (−2..+2) and
`requires`; add a search plan entry in `researcher.PLAN` for every class it requires
(`test_every_required_class_has_a_search_plan` enforces this), and a weighted score will
appear automatically. While you are there, re-baseline the gate: editing the rubric changes its
hash, and every run is blocked until `data/gate_baseline.json` is updated deliberately.

**A new mechanical dimension** — add a `mechanical` block to the dimension in the rubric
(`procedure`, `facts`) and a `def <procedure>(facts) -> (anchor | None, why)` in
`scoring.MECHANICAL_PROCEDURES`. Return `None` for a fact set the rubric cannot place; the
dimension is then refused rather than scored. The fixture-migration test will tell you which
records now disagree.

**A new disqualifier class** — add it to `data/disqualifier_rules.json` with the classes that
can carry it. If no existing evidence class can, add one to the vocabulary first: a category
whose rule names no admissible source is a rule that cannot be enforced, which is how
`predicate_offence` went unimplemented until `court_or_regulator_record` existed.

**A new provider** — add a `_call_<provider>` in `llm.py` returning
`{data, usage, raw_model, cost_usd}` and a branch in `provider()`. OpenRouter is preferred
because it reports per-call cost.

## 12. Configuration

| Variable | Default | Effect |
|---|---|---|
| `DATABASE_URL` | unset | Postgres. Unset keeps the JSON snapshot and the admin key |
| `EVIDENCE_ADMIN_KEY` | none | demo only: required for every mutating route; 503 if unset. Ignored when `DATABASE_URL` is set |
| `EVIDENCE_BOOTSTRAP_EMAIL` / `EVIDENCE_BOOTSTRAP_PASSWORD` | none | first operator, created when the table is empty. No default |
| `EVIDENCE_COOKIE_SECURE` | unset | `1` marks the session cookie Secure |
| `EVIDENCE_PERSIST_DIR` | `data/` | directory for `runtime.json` (store delta) and `state.json` (kill switch) when there is no database |
| `EVIDENCE_PROVIDER` | auto | `replay` \| `openrouter` \| `anthropic` |
| `EVIDENCE_MODEL` | `anthropic/claude-sonnet-4.6` | producer model |
| `EVIDENCE_VALIDATOR_MODEL` | = producer | Watson's model |
| `EVIDENCE_MAX_TOKENS` | `2000` | per call |
| `EVIDENCE_SEED` | `0` | fixed seed pinned with temperature 0 on live validator calls (best-effort reproducibility) |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` | none | optional: both set turns on tracing of model calls, one trace per job. Sends prompts, including evidence text, and outputs to Langfuse |
| `LANGFUSE_BASE_URL` | Langfuse Cloud (EU) | Langfuse region or self-hosted URL |
| `EVIDENCE_CONTACT_EMAIL` | placeholder | SEC EDGAR User-Agent (SEC asks for a contact) |
| `OPENROUTER_API_KEY` | none | enables live mode, reports cost |
| `ANTHROPIC_API_KEY` | none | direct alternative, no cost reported |
| `TAVILY_API_KEY` | none | enables Sherlock's web search |
| `COMPANIES_HOUSE_API_KEY` | none | UK register |
| `COMPANIES_HOUSE_ENV` | `live` | `live` \| `sandbox` — a key works on exactly one |
| `NZBN_API_KEY` | none | NZBN API v5; without it NZ uses the public register |

Provider selection is `EVIDENCE_PROVIDER` → `OPENROUTER_API_KEY` → `ANTHROPIC_API_KEY` →
`replay`. No key means no model call, ever.
