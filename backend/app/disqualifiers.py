"""C7 — source tiers, enforced at the disqualifier write path.

The rule was documented in the controls table, restated in ``data/disqualifiers.json``, and
enforced by nothing: no code read a source tier, and no test asked. That is precisely the
failure the register charges the reference deployment with (F4: "a rule that is documented
but unenforced is not a control"), reproduced here — which is why it was worth fixing rather
than describing.

The enforcement point is the only path that can create an adverse finding. A finding whose
category requires an official record must cite one; otherwise the write is refused with the
cited classes named. There is no "advisory" mode: an inadmissible finding never enters the
ledger, so it can never be verified into a rejection later.

``court_or_regulator_record`` exists because ``predicate_offence`` had no admissible class in
the fourteen-class vocabulary. The rule was not merely unenforced, it was inexpressible.
"""

from __future__ import annotations

import json
from pathlib import Path

RULES_PATH = Path(__file__).resolve().parents[2] / "data" / "disqualifier_rules.json"
RULES = json.loads(RULES_PATH.read_text())
CLASSES: dict[str, dict] = RULES["classes"]

# Every class any category accepts as official. The scoring rubric's own vocabulary does not
# contain them all (``court_or_regulator_record`` is disqualifier-only), so this set is part
# of the canonical vocabulary the fixture test checks against.
OFFICIAL_CLASSES = {c for meta in CLASSES.values() for c in meta["official"]}


class InadmissibleFinding(ValueError):
    """A finding that may not be written. The message names every reason it failed."""


def validate_candidate(candidate: dict, evidence_by_id: dict) -> list[str]:
    """Reasons this finding cannot be written. An empty list means admissible."""
    problems: list[str] = []
    cls = (candidate.get("class") or "").strip()
    if cls not in CLASSES:
        problems.append(
            f"unknown class '{cls or '(none)'}'; known classes are {sorted(CLASSES)}"
        )
    if not (candidate.get("basis") or "").strip():
        problems.append("a finding requires a stated basis")

    if cls in CLASSES:
        admissible = set(CLASSES[cls]["official"])
        cited = [evidence_by_id.get(s) for s in candidate.get("sources") or []]
        kinds = sorted({d["kind"] for d in cited if d and d.get("kind")})
        if not any(d and d.get("kind") in admissible for d in cited):
            problems.append(
                f"class '{cls}' requires an official record ({', '.join(sorted(admissible))}); "
                f"cited classes were {', '.join(kinds) if kinds else 'none'}"
            )

    if candidate.get("verified_by") and not candidate.get("verified_at"):
        problems.append(
            "a named verifier requires a verification timestamp — a name without a time "
            "cannot be audited"
        )
    return problems


def admitted(candidate: dict, evidence_by_id: dict) -> bool:
    """True when the finding may be written."""
    return not validate_candidate(candidate, evidence_by_id)
