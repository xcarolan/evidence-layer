# Evidence Layer

A reference implementation of an auditable LLM pipeline: deterministic scoring, a fail-closed human gate on
adverse findings, a measured review ledger, and a failure register with ten real incidents behind eleven controls.

It ships with synthetic third-party risk assessments. By default it runs in replay: no model is called, no
API key is required, and every figure on the shipped records is reproducible from the fixtures in this
repository. With provider keys set, it can also assess a counterparty you add, using real model calls
(see [Live mode](#live-mode--assessing-a-real-counterparty)).

## Running it

It is a normal web application — something has to execute it. Three ways:

**Locally** (Python 3.10+, nothing else — no database, no keys, no network):

```bash
git clone git@github.com:xcarolan/evidence-layer.git
cd evidence-layer
./run.sh
```

Then open <http://127.0.0.1:8080>. `run.sh` creates a virtualenv, installs dependencies, and starts the
server. If the port is busy: `PORT=8081 ./run.sh`. It generates and prints an admin key for that run — there is no
default, because a default key is the same as no authentication. This path does not use a database.

**On one host** (Postgres, named operators, live research that survives a restart). Copy `.env.example` to
`.env`, set `EVIDENCE_BOOTSTRAP_EMAIL` and `EVIDENCE_BOOTSTRAP_PASSWORD`, then:

```bash
docker compose up -d
```

Open <http://127.0.0.1:8080> and sign in at `/admin`. What that process actually does is the next section.
`./run.sh` remains the no-database demo.

**In a container, without the database:**

```bash
docker build -t evidence-layer .
docker run --rm -p 8080:8080 -e EVIDENCE_ADMIN_KEY="$(openssl rand -hex 16)" evidence-layer
```

Stop `./run.sh` and the one-shot container with Ctrl-C. Stop the host deployment with `docker compose down`.
The database volume survives that. `docker compose down -v` deletes it.

On the demo path, runtime state (console-added records, corrections, and the kill-switch decision) is written
to `data/runtime.json` and `data/state.json` — both gitignored — and survives a restart, as do
attestations and finding verifications. In-flight jobs do not. The reset button on `/admin` returns to the seeded fixtures and clears
the runtime delta. The fixtures themselves stay read-only.

---

## The reference deployment

`./run.sh` is the demo. It keeps a JSON snapshot and a single admin key, and it needs no database. The
reference deployment is the same application with `DATABASE_URL` set. `docker compose up -d` is that
deployment on one machine. It does not add a second product, a tenant per customer, or another orchestrator.

### Store

With a database, each change appends a `record_versions` row. The record a page reads is the latest version.
Nothing updates an old version in place. Fixture files under `data/` are never written.

Attestations, kill-switch decisions, specs, and jobs are rows in the same database. A restart resumes a job
at the stage it had reached, instead of dropping it. Deleting a runtime record appends a `delete` version:
the record leaves the register, its history stays, and its id is not reused. `reset()` deletes the runtime rows and leaves the
fixture seed (`reason = seed` on the version table, `source = fixture` on evidence).

Without `DATABASE_URL`, none of that connects. The process keeps using `runtime.json` and `state.json`.

The schema is `backend/sql/001_init.sql`. It is applied on startup. There is no migration tool.

### Operators

Mutating routes require a signed-in operator. `POST /api/login` sets a session cookie named
`evidence_session`. The cookie is `HttpOnly` and `SameSite=Lax`. Set `EVIDENCE_COOKIE_SECURE=1` when a
reverse proxy terminates TLS, so the cookie is also `Secure`. On localhost over plain HTTP, leave it unset
or the browser will not send it.

The actor on a job, the reviewer on an attestation, and the verifier on a finding are the signed-in
operator. The request body does not get to choose those names. Sending someone else's name on a finding is
refused (422). Leaving the verifier empty is still allowed: the finding is admitted and the verdict stays
`PENDING_VERIFICATION` until that same person verifies it, with a timestamp.

No operator configured returns **503**. A missing session returns **401**. The first account is created from
`EVIDENCE_BOOTSTRAP_EMAIL` and `EVIDENCE_BOOTSTRAP_PASSWORD` only when the operators table is empty. There
is no default password in the image. If those two variables are empty, every mutation returns 503. Sign in
at `/admin`. `EVIDENCE_BOOTSTRAP_NAME` is optional. It defaults to the part of the email before `@`.

The demo path is unchanged. `./run.sh` prints an `EVIDENCE_ADMIN_KEY` for that process, and mutating routes
require the `X-Admin-Key` header. An unset key is 503. A wrong key is 403. That header is ignored once
`DATABASE_URL` is set.

### Live publish

A live run whose registration is still the placeholder (`—`, blank, or `unknown`) is refused at publish,
unless a `registry_extract` document bound a number. The bound value is a Companies House company number,
an EDGAR CIK, or an NZBN, taken from the extract. It is written onto the record, and then the record
publishes. A live run that already carries a real registration keeps it.

Replay of the shipped fixtures does not pass through this check. Those specs are not live runs.

### One host

`docker-compose.yml` starts two services:

- Postgres 16, with a named volume, not published to the host.
- The app, built from the `Dockerfile`, listening on `127.0.0.1:8080` only.

Put the host's existing reverse proxy in front of that port for TLS. Do not publish Postgres.

`GET /healthz` is open. It returns `{"ok": true, "database": true}` when the database answers, and 503
when a configured database does not. With no `DATABASE_URL` it reports `database: false` and stays 200,
because the demo has nothing to ping.

Provider keys stay in `.env`, which Compose interpolates into the app container. Copy them from
`.env.example`: `OPENROUTER_API_KEY` or `ANTHROPIC_API_KEY`, plus `TAVILY_API_KEY`,
`COMPANIES_HOUSE_API_KEY`, and `NZBN_API_KEY` when Sherlock should research a real company. None of them
are baked into the image. With no model key, a runtime spec falls back to replay.

CI (`.github/workflows/ci.yml`) runs the suite on Python 3.10 and 3.12 against a disposable Postgres, then
`scripts/gate.py`. The demo tests never see `DATABASE_URL`. The Postgres tests run only when
`EVIDENCE_TEST_DATABASE_URL` names a database they are allowed to empty. They delete every row.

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
| [`/review`](http://127.0.0.1:8080/review) | The human-review queue: fields awaiting attestation and findings awaiting a verifier, with the actions to clear them |
| [`/controls`](http://127.0.0.1:8080/controls) | The regression gate, live coverage figures, and the control set with its known limits |
| [`/failure-register`](http://127.0.0.1:8080/failure-register) | Ten failures, eleven controls, one still open |
| [`/corrections`](http://127.0.0.1:8080/corrections) | A correction that names what was wrong and who changed it |
| [`/admin`](http://127.0.0.1:8080/admin) | **The operator console.** Pick a spec, run it, and watch six stages execute server-side; the new record appears on the list |

The console also lists jobs. Each has a log of its stage events, and an unfinished job can be stepped on. Runtime specs and runtime records can be
deleted (records from the register or the record page); fixtures cannot. Evidence pages render document bodies
as basic markdown, with the HTML escaped and only web, mail, site-path and fragment links made clickable. The
review queue is empty while publication is suspended.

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
| C9 | Per-route authorisation | Mutating routes need a signed-in operator when `DATABASE_URL` is set, or `X-Admin-Key` on the demo path. An unconfigured server returns 503, not "allow" |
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
  prompts/                producer, Watson and classifier prompts, as editable markdown
  counterparties/         10 synthetic records
  evidence/               26 synthetic source documents
backend/
  sql/001_init.sql        the Postgres schema, applied on startup
  app/scoring.py          deterministic scorer, mechanical procedures — the piece that must be right
  app/store.py            fixtures in memory; JSON snapshot, or append-only Postgres versions
  app/db.py               connections, versions, jobs, sessions
  app/operators.py        accounts, scrypt passwords, the session cookie
  app/runner.py           run engine: six stages, one call at a time
  app/llm.py              provider transport, citation fence, prompt loading, producer and Watson calls
  app/disqualifiers.py    C7: the source-tier rule at the finding write path
  app/gate.py             the rubric fingerprint a run may start under
  app/researcher.py       Sherlock: discovery plan, fetch, classify
  app/registries.py       SEC EDGAR, Companies House, NZBN / Companies Register
  app/main.py             FastAPI pages and API, including /healthz and /api/login
  app/mcp_server.py       read-only MCP tools over the same routes, kill switch included
  tests/                  the demo suite, plus Postgres tests when a disposable database is set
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
docker-compose.yml        Postgres 16 and the app, bound to 127.0.0.1:8080
.github/workflows/ci.yml  tests on 3.10 and 3.12 against a disposable Postgres, then the gate
```

Six stages, in this order: **research → propose → validate → compute → review → publish**.
Research is Sherlock finding evidence; propose is Sherlock choosing anchors; validate is
Watson trying to break them; only then does code compute a score. Validation runs before
scoring so a refused finding is never turned into a number. In a live run a refused dimension
gets one re-anchor: the producer sees Watson's reason, proposes again, and Watson checks again.
Whatever is still refused is set to `null`.

The console at `/admin` is the operator surface: it takes a specification, walks it through
research → propose → validate → compute → review → publish one stage per request, and appends
the resulting record to the store. Running a counterparty mutates state. On the demo path those
routes require the admin key. On the reference deployment they require the signed-in operator.

### Where evidence comes from

| Source | Jurisdiction | Needs a key | What it yields |
|---|---|---|---|
| SEC EDGAR | US | no | filer identity, XBRL financials with prior year, 10-K/10-Q filing indexes, audit opinion excerpts from annual reports |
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
re-asked once, then refused. Set `research=true` when creating the entity to let Sherlock web-search and query the registries instead
(this needs `TAVILY_API_KEY`, and the job fails at the research stage without it or in replay). The aggregate is still computed in code, and the fail-closed gate still applies:
in testing, a well-documented counterparty came back `INDETERMINATE` because no adverse-media evidence was
supplied for the highest-weighted dimension. Refusing to score silence is the point.

**If you assess a real company:** this is an assessment aid, not a published rating. Output can be wrong and
reproducibility is best-effort (temperature 0, fixed seed) rather than guaranteed. Do not circulate an assessment
of a named entity without human sign-off.

### Editing the prompts

The three prompts are `data/prompts/producer.md`, `watson.md` and `classifier.md`. They are read at startup, so
restart after an edit. Each record carries a version derived from the producer and Watson prompt text. The
classifier prompt is not versioned on the record.

## MCP server — the register as agent tools

`backend/app/mcp_server.py` exposes the register to any MCP client (Claude Code, Claude Desktop, an agent
framework) over stdio. With the venv `run.sh` created:

```bash
claude mcp add evidence-layer -- "$PWD/.venv/bin/python" -m app.mcp_server   # run from backend/
```

| Tool | Returns |
|---|---|
| `list_counterparties` | Verdict, score and coverage for every record |
| `get_assessment` | One record: dimensions, anchors, cited evidence, disqualifiers, flags, `applied_rule` |
| `get_evidence` | A source document and its provenance, the body marked as untrusted text |
| `get_regression_gate` | The C3 gate — the same result CI enforces |
| `get_review_queue` | What still needs a human before sign-off |
| `get_coverage` | How much of the register rests on reviewed evidence |
| `get_failure_register` | The failures behind the controls |

Four decisions, each tested in `backend/tests/test_mcp.py`:

- **Read-only, by design.** No tool attests, verifies, runs, deletes or suspends. Those are decision rights
  held by named people (C2, C5, C10). An agent that could attest its own findings would put the model back
  inside the boundary this repository exists to draw. Every tool carries `read_only_hint`.
- **One code path.** Each tool calls the function its HTTP route serves, so the kill switch withholds through
  MCP exactly as it does on `/api` — an agent sees `SUSPENDED` and no number.
- **Fresh on every call.** The MCP process re-reads the store and the publication state before answering, so a
  takedown in the console applies on the next call, not the next restart.
- **Evidence is data.** Researched bodies are web text; `get_evidence` returns them in an envelope marked
  `untrusted_source_text`, with provenance, so the calling model is told the text carries no authority.

## Tests

```bash
cd backend && ../.venv/bin/python -m pytest tests/ -q
```

The suite covers the scorer (anchor arithmetic, evidence refusal, verdict precedence, coverage floor, the
mechanical procedure and its refusal cases), the finding write path (C7 on the corpus and through the API), the
HTTP layer (auth on mutations, the fail-closed gate as served, the gate result, the withholding switch, the
coverage ledger), and — when `EVIDENCE_TEST_DATABASE_URL` points at a disposable database — versions, sessions,
and job resume. The golden-anchor test is the same gate the running app reports on `/controls` and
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
- Durable run history on the demo path. `./run.sh` keeps published records, runtime evidence,
  attestations, corrections and the kill-switch decision in `data/runtime.json` and `data/state.json`.
  In-flight jobs on that path are still in memory. `docker compose up -d` is the path that
  appends versions, keeps an attestation ledger, and resumes a job after a restart.
- Guaranteed validator reproducibility. The validator is pinned — temperature 0 and a fixed seed — and re-measured
  3/3 identical on identical input, but a provider can still route to a different backend, so determinism is
  best-effort, not contractual, and flags stay triage-only.
- A mechanical anchor for every dimension. One of five (`data_protection`) is computed from facts; the other four
  are still model anchors, which is the part of the claim that remains an aspiration rather than a property.
- A gate on *prompt* drift. The rubric fingerprint blocks a run; a prompt edit is recorded per record
  (`prompt_version`) but does not block, because prompts change constantly during development.
