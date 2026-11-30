"""In-memory record store.

The demo seeds from the fixtures on disk and then accepts new records produced by
the run engine. State is in memory on purpose: a restart returns the demo to a
known state, which is what makes it reproducible.

The reference deployment replaces this with Postgres and appends a version per
change rather than mutating a row.
"""

from __future__ import annotations

import json
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
DATA = BASE / "data"

_records: dict[str, dict] = {}
_evidence: dict[str, dict] = {}
_corrections: list[dict] = []


def load() -> None:
    """Seed from fixtures. Idempotent."""
    _records.clear()
    for p in sorted((DATA / "counterparties").glob("*.json")):
        rec = json.loads(p.read_text())
        _records[rec["id"]] = rec
    _evidence.clear()
    for p in sorted((DATA / "evidence").glob("*.json")):
        doc = json.loads(p.read_text())
        _evidence[doc["id"]] = doc


def all_records() -> dict[str, dict]:
    """Every counterparty record, keyed by id. Seeds on first call."""
    if not _records:
        load()
    return _records


def get(cid: str) -> dict | None:
    """One record by id, or None."""
    return all_records().get(cid)


def evidence(eid: str) -> dict | None:
    """One evidence document by id, or None."""
    if not _evidence:
        load()
    return _evidence.get(eid)


def evidence_pool() -> list[dict]:
    """Every evidence document, as a list."""
    if not _evidence:
        load()
    return list(_evidence.values())


def add_evidence(doc: dict) -> dict:
    """Add a document from the researcher or the operator. Must carry an id and a kind."""
    all_records()  # ensure the seed ran
    _evidence[doc["id"]] = doc
    return doc


def add(record: dict) -> dict:
    """Add a record produced by a run. Replaces any record with the same id."""
    all_records()[record["id"]] = record
    return record


def reset() -> None:
    """Return to the seeded fixtures and drop any corrections."""
    load()
    _corrections.clear()


def add_correction(entry: dict) -> None:
    """Log a correction against a record."""
    _corrections.append(entry)


def corrections() -> list[dict]:
    """Corrections from the global log plus those recorded on each record, newest first."""
    out = list(_corrections)
    for rec in all_records().values():
        for c in rec.get("corrections", []):
            out.append({**c, "counterparty": rec["id"], "legal_name": rec["legal_name"]})
    out.sort(key=lambda e: e.get("date", ""), reverse=True)
    return out


load()
