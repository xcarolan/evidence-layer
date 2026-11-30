"""Measure whether the live validator (Watson) reproduces itself across runs.

F10 recorded the validator as non-reproducible — a model pass over prose whose flag
set changed between identical runs. With temperature 0 + a fixed seed now pinned in
``llm.py``, run ``validate_proposal`` three times on identical input and compare the
verdict signature. This spends a few cents and hits the network, so it is a script,
not a test.

Usage::

    python scripts/measure_repro.py

Credentials come from the environment, or from a ``.env``-style file named by
``EVIDENCE_ENV_FILE`` (defaulting to the author's secret store). Nothing is printed.
"""

import json
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "backend"))

# Load provider creds without printing them. A missing file is fine — fall back to
# ambient environment variables.
_env_file = Path(os.environ.get("EVIDENCE_ENV_FILE", Path.home() / ".hermes/secrets/evidence-layer.env"))
if _env_file.exists():
    for line in _env_file.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k, v.strip().strip('"').strip("'"))
os.environ["EVIDENCE_PROVIDER"] = "openrouter"

from app import llm  # noqa: E402
from app.scoring import load_anchors  # noqa: E402

ANCHORS = load_anchors(REPO / "data" / "anchors.json")
rec = json.loads((REPO / "data" / "counterparties" / "CP-0001.json").read_text())

entity = {"legal_name": rec["legal_name"], "jurisdiction": rec["jurisdiction"],
          "sector": rec["sector"]}

# Fixed proposal: CP-0001's recorded dimensions that carry a score.
dimensions = {d: v for d, v in rec["dimensions"].items() if v.get("score") is not None}

# Evidence cited by any dimension.
ids = sorted({eid for d in rec["dimensions"].values() for eid in d.get("sources", [])})
evidence = [json.loads((REPO / "data" / "evidence" / f"{eid}.json").read_text())
            for eid in ids]

print(f"provider={llm.provider()} model={llm.VALIDATOR_MODEL} seed={llm.DETERMINISTIC_SEED}")
print(f"dims scored: {list(dimensions)}")
print(f"evidence docs: {len(evidence)}")
print()

runs = []
for i in range(3):
    out = llm.validate_proposal(ANCHORS, entity, evidence, dimensions)
    checks = out.get("checks") or {}
    sig = {d: (checks.get(d) or {}).get("verdict") for d in dimensions}
    runs.append(sig)
    print(f"run {i + 1}: {json.dumps(sig, sort_keys=True)}")

identical = all(runs[0] == r for r in runs[1:])
print()
print(f"identical across 3 runs: {identical}")
