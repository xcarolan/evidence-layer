# Evidence Layer

A reference implementation of an auditable LLM pipeline: deterministic scoring, a fail-closed human gate on
adverse findings, a measured review ledger, and a failure register with ten real incidents behind eleven controls.

It runs on synthetic third-party risk assessments. No model is called, no API key is required, and every
published figure is reproducible from the fixtures in this repository.

## Running it

It is a normal web application — something has to execute it. Two ways:

**Locally** (Python 3.10+, nothing else — no database, no keys, no network):

```bash
git clone git@github.com:xcarolan/evidence-layer.git
cd evidence-layer
./run.sh
```

Then open <http://127.0.0.1:8080>. `run.sh` creates a virtualenv, installs four dependencies, and starts the
server. If the port is busy: `PORT=8081 ./run.sh`. It generates and prints an admin key for that run — there is no
default, because a default key is the same as no authentication.

**In a container:**

```bash
docker build -t evidence-layer .
docker run --rm -p 8080:8080 -e EVIDENCE_ADMIN_KEY="$(openssl rand -hex 16)" evidence-layer
```

Stop either with Ctrl-C. The fixtures stay read-only and reproducible; runtime state (console-added
records, corrections, and the kill-switch decision) is written to `data/runtime.json` and
`data/state.json` — both gitignored — and survives a restart. The reset button on `/admin` returns to
the seeded state and clears those files.

---

## Why this exists

A foundational model cannot be validated. Its weights, training data and methodology are unavailable, and the
provider will not explain any particular output. The guidance response is not to give up but to **relocate the
model boundary**: everything built *around* the model is yours, and is validatable in the ordinary way.

That layer is the prompts, the corpus, the guardrails, the human decision rights, the evaluation set and the
logging. Most LLM deployments have it implicitly. This one has it explicitly, with a control per element and a
record of the real failure that produced each control.

**The model never gets the last word on a published number.** It supplies evidence, confidence and a proposed
anchor. Code computes the figure.

---

## What the demo shows

Ten counterparties, each assessed across five weighted dimensions. Start at `/` and follow the records that
carry the argument:

| Go to | What it demonstrates |
|---|---|
| [`/c/CP-0003`](http://127.0.0.1:8080/c/CP-0003) | The validator catching a summary that contradicts its own score |
| [`/c/CP-0004`](http://127.0.0.1:8080/c/CP-0004) | A confirmed sanctions match that **cannot** produce a rejection — no named verifier |
| [`/c/CP-0005`](http://127.0.0.1:8080/c/CP-0005) | The same class of finding, verified by a person — now enforceable |
| [`/c/CP-0010`](http://127.0.0.1:8080/c/CP-0010) | Below the coverage floor, so no number is published at all |
| [`/c/CP-0002`](http://127.0.0.1:8080/c/CP-0002) | One dimension refused for lack of a source, the record scored on the rest |
| [`/controls`](http://127.0.0.1:8080/controls) | The regression gate, live coverage figures, and the control set with its known limits |
| [`/failure-register`](http://127.0.0.1:8080/failure-register) | Ten failures, eleven controls, one still open |
| [`/corrections`](http://127.0.0.1:8080/corrections) | A correction that names what was wrong and who changed it |
| [`/admin`](http://127.0.0.1:8080/admin) | **The operator console.** Pick a spec, run it, and watch six stages execute server-side; the new record appears on the list |

CP-0004 and CP-0005 are the pair worth reading together. Identical category of finding, opposite outcome, and
the only difference is a human name and a timestamp.

---

## The controls

| # | Control | Enforced by |
|---|---|---|
| C1 | Deterministic scoring | Code computes the number from anchor values; every figure carries an `applied_rule`. One dimension is anchored by a facts procedure in code, not by the model |
| C2 | Fail-closed human gate | A disqualifier needs a named verifier; without one the verdict is `PENDING_VERIFICATION`, never `REJECTED` |
| C3 | Regression anchors | Two locked records, ±0.3; `scripts/gate.py` runs in CI, and a run refuses to start when the rubric hash is not the recorded baseline |
| C4 | Structural validator | Named-pattern scan emitting typed flags — temperature 0 + fixed seed, reproducible best-effort |
| C5 | Review ledger | Field-level attestation with reviewer and timestamp, reported honestly (60% here) |
| C6 | Evidence sufficiency | A dimension with no source is refused a number, not scored zero |
| C7 | Source tiers | Enforced at the only write path that can create a finding: a class requiring an official record is refused (422) without one |
| C8 | Corrections log | Dated, attributed, versioned rather than overwritten |
| C9 | Per-route authorisation | Mutating routes need `X-Admin-Key`; an unconfigured server returns 503, not "allow" |
| C10 | Kill switch | Served output withheld — verdict, score, dimensions, findings — without touching stored data, with the decision recorded |
| C11 | Run traceability | Every record carries run id, trace id, model, cost, a prompt version derived from the prompt text, and the rubric fingerprint |

---

## Three design decisions worth arguing about

**There is no flag-based publishing gate, deliberately.** The obvious gate — *do not publish while an open
high-confidence flag exists* — was rejected after measurement: two consecutive audits of the same record with
identical input produced different flag sets (same count, different membership, different severities). The
validator is now pinned — temperature 0 and a fixed seed, re-measured 3/3 identical — but that reproducibility
is best-effort, not a guarantee, and "re-audit until it clears" would still be sampling until the answer is
convenient. Flags are a **triage signal**; the attestation is the published evidence. See F10.

**INDETERMINATE publishes no number.** Below 60% weighted coverage the record carries a verdict and a reason but
no score. A partial figure that depends on which two dimensions happened to have evidence is not a weaker
number, it is a different claim.

**One dimension is not the model's to score.** `data_protection` is anchored by a decision procedure in code over
affirmative facts (`scoring.data_protection_v1`): the model supplies `independent_attestation_current`,
`breach_disclosed`, and so on; the anchor is arithmetic. A recorded anchor that disagrees is kept as
`recorded_anchor` for the audit trail and never published. The other four dimensions are still model anchors — that
is the honest state of the migration, and it is what the system this descends from did for two of its five.

---

## Honesty about the fixtures

Every counterparty, document, registration number and person in `data/` is synthetic and generated for this
demo. Nothing here describes a real entity. That is a deliberate constraint: a system that publishes
assessments of named parties should not be demonstrated on named parties.

The evidence documents are served by the application itself, so every citation on every record resolves to
something a reviewer can read.

---

## Layout

```
data/                     anchors, disqualifier rules, gate baseline, failure register, specs
  counterparties/         10 synthetic records
  evidence/               26 synthetic source documents
backend/
  app/scoring.py          deterministic scorer, mechanical procedures — the piece that must be right
  app/store.py            record store — fixtures in memory, runtime delta persisted as JSON
  app/runner.py           run engine: six stages, one call at a time
  app/llm.py              provider transport, citation fence, Watson prompt
  app/disqualifiers.py    C7: the source-tier rule at the finding write path
  app/gate.py             the rubric fingerprint a run may start under
  app/researcher.py       Sherlock: discovery plan, fetch, classify
  app/registries.py       SEC EDGAR, Companies House, NZBN / Companies Register
  app/main.py             FastAPI: 8 pages, 14 API routes
  tests/                  128 tests
frontend/
  templates/              Jinja2
  static/style.css        one stylesheet, no build step
docs/
  ARCHITECTURE.md         stages, agents, invariants, module contracts, config
  API.md                  every route, with examples
  DATA_MODEL.md           anchors, specs, evidence, records, jobs
scripts/
  gate.py                 run the regression gate; exits non-zero on failure (CI calls this)
  measure_repro.py        re-runs the F10 reproducibility measurement (spends money, not a test)
.github/workflows/ci.yml  tests on 3.10 and 3.12, then the gate
```

Six stages, in this order: **research → propose → validate → compute → review → publish**.
Research is Sherlock finding evidence; propose is Sherlock choosing anchors; validate is
Watson trying to break them; only then does code compute a score. Validation runs before
scoring so a refused finding is never turned into a number.

The console at `/admin` is the operator surface: it takes a specification, walks it through
research → propose → validate → compute → review → publish one stage per request, and appends
the resulting record to the store. Running a counterparty mutates state, so those routes
require the admin key.

### Where evidence comes from

| Source | Jurisdiction | Needs a key | What it yields |
|---|---|---|---|
| SEC EDGAR | US | no | filer identity, XBRL financials, 10-K/10-Q filing indexes |
| Companies House | UK | `COMPANIES_HOUSE_API_KEY` | register entry, PSC statement, accounts history |
| NZ Companies Register | NZ | no (public page) | entity name, company number, NZBN, status |
| NZBN API v5 | NZ | `NZBN_API_KEY` | the same, from the supported API |
| Tavily web search | any | `TAVILY_API_KEY` | commentary, classified — rarely a primary document |

Registries run first; Sherlock only web-searches the classes a registry did not settle. A
register entry outranks a web page, and a dimension no source could evidence stays `null`.

### Live mode — assessing a real counterparty

Out of the box the demo replays recorded anchors: deterministic, free, no keys. To make real model calls,
paste documents into `/admin` and set one of these before starting:

```bash
export OPENROUTER_API_KEY=...      # preferred; also returns per-call cost
export ANTHROPIC_API_KEY=...       # direct, no cost reported
export EVIDENCE_MODEL=anthropic/claude-sonnet-4.6   # optional
```

Or put them in a `.env` file (copy `.env.example`) — `run.sh` loads it automatically, and `.env` is gitignored.

You supply the evidence. By default Sherlock performs no retrieval — it says so explicitly — and the
model may only cite the document identifiers it was given — a proposal that invents a source is rejected and
re-asked once, then refused. Set `research=true` when creating the entity to let Sherlock web-search and query the registries instead. The aggregate is still computed in code, and the fail-closed gate still applies:
in testing, a well-documented counterparty came back `INDETERMINATE` because no adverse-media evidence was
supplied for the highest-weighted dimension. Refusing to score silence is the point.

**If you assess a real company:** this is an assessment aid, not a published rating. Output can be wrong and
reproducibility is best-effort (temperature 0, fixed seed) rather than guaranteed. Do not circulate an assessment
of a named entity without human sign-off.

## Tests

```bash
cd backend && ../.venv/bin/python -m pytest tests/ -q
```

The suite covers the scorer (anchor arithmetic, evidence refusal, verdict precedence, coverage floor, the
mechanical procedure and its refusal cases), the finding write path (C7 on the corpus and through the API), and
the HTTP layer (auth on mutations, the fail-closed gate as served, the gate result, the withholding switch, the
coverage ledger). The golden-anchor test is the same gate the running app reports on `/controls` and
`scripts/gate.py` runs in CI — if a change moves CP-0001 or CP-0002 outside ±0.3, the test, the page and the build
all fail.

One measurement the suite deliberately cannot make: whether the live validator reproduces itself.
`scripts/measure_repro.py` runs Watson three times on identical input and compares the verdict signature —
the source of the "3/3 identical" claim in F10. It spends a few cents and hits the network, so it is a script,
not a test.

## What this does not implement

- Live-researched fixtures. The ten shipped records are authored fixtures, not the output of a live research
  run — the demo stays reproducible with no keys or network. The research stage itself is implemented (registries
  plus Sherlock web search, see "Where evidence comes from") and runs when a record is driven from `/admin` with
  the relevant keys.
- Durable run history and attestations. Published records, runtime evidence, corrections and the
  kill-switch decision survive a restart (see `data/runtime.json` and `data/state.json`); in-flight
  jobs, the specs that produced them, and attestations are still in memory and are lost on restart.
- Guaranteed validator reproducibility. The validator is pinned — temperature 0 and a fixed seed — and re-measured
  3/3 identical on identical input, but a provider can still route to a different backend, so determinism is
  best-effort, not contractual, and flags stay triage-only.
- A mechanical anchor for every dimension. One of five (`data_protection`) is computed from facts; the other four
  are still model anchors, which is the part of the claim that remains an aspiration rather than a property.
- A gate on *prompt* drift. The rubric fingerprint blocks a run; a prompt edit is recorded per record
  (`prompt_version`) but does not block, because prompts change constantly during development.
