#!/usr/bin/env python3
"""Run the regression gate and exit non-zero when it fails.

Calls the same function `/api/gate` serves, so the script, the page and CI cannot disagree:
the locked anchors reproduce inside tolerance AND the rubric on disk carries the hash the
anchors were established against. A change that moves either one fails here first.

    .venv/bin/python scripts/gate.py        # local, using the venv run.sh created
    python scripts/gate.py                  # CI, where the dependencies are installed
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.gate import result  # noqa: E402

if __name__ == "__main__":
    outcome = result()
    print(json.dumps(outcome, indent=2))
    sys.exit(0 if outcome["passed"] else 1)
