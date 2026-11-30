"""Record store: fixtures in memory, runtime delta persisted as JSON.

The demo seeds from the fixtures on disk and then accepts new records produced by
the run engine. Fixtures are read-only and stay reproducible; the *runtime* delta —
records and evidence added from the console, plus the corrections log — is written
to ``runtime.json`` so a restart keeps the operator's work without touching the
fixtures. ``reset()`` returns to the seeded state and clears the runtime delta.

The reference deployment replaces the JSON snapshot with Postgres and appends a
version per change rather than mutating a row.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
DATA = BASE / "data"
RUNTIME_FILE = Path(os.getenv("EVIDENCE_PERSIST_DIR", str(DATA))) / "runtime.json"

_records: dict[str, dict] = {}
_evidence: dict[str, dict] = {}
_corrections: list[dict] = []
# Findings added through the admin path, keyed by record id. Held outside _records so a
# fixture file is never mutated: the overlay is part of the runtime snapshot instead.
_dq_overlay: dict[str, list[dict]] = {}
# Field-level human attestations, keyed by record id then dimension. Held outside
# _records so a fixture's ``review`` map is never written back to disk.
_review_overlay: dict[str, dict] = {}
_fixture_record_ids: set[str] = set()
_fixture_evidence_ids: set[str] = set()


def load() -> None:
    """Seed from fixtures only. Idempotent. Runtime state is overlaid separately."""
    _records.clear()
    _evidence.clear()
    _fixture_record_ids.clear()
    _fixture_evidence_ids.clear()
    for p in sorted((DATA / "counterparties").glob("*.json")):
        rec = json.loads(p.read_text())
        _records[rec["id"]] = rec
        _fixture_record_ids.add(rec["id"])
    for p in sorted((DATA / "evidence").glob("*.json")):
        doc = json.loads(p.read_text())
        _evidence[doc["id"]] = doc
        _fixture_evidence_ids.add(doc["id"])


def _load_runtime() -> None:
    """Overlay the persisted runtime delta, if any. A corrupt file is ignored."""
    if not RUNTIME_FILE.exists():
        return
    try:
        snap = json.loads(RUNTIME_FILE.read_text())
    except (json.JSONDecodeError, OSError):
        return
    if not isinstance(snap, dict):
        return
    for rid, rec in (snap.get("records") or {}).items():
        _records[rid] = rec
    for eid, doc in (snap.get("evidence") or {}).items():
        _evidence[eid] = doc
    _corrections[:] = snap.get("corrections") or []
    _dq_overlay.clear()
    _dq_overlay.update(snap.get("disqualifiers") or {})
    _review_overlay.clear()
    _review_overlay.update(snap.get("review") or {})


def persist() -> None:
    """Write the runtime delta — everything not in the fixtures — to disk."""
    snap = {
        "records": {k: v for k, v in _records.items() if k not in _fixture_record_ids},
        "evidence": {k: v for k, v in _evidence.items() if k not in _fixture_evidence_ids},
        "corrections": list(_corrections),
        "disqualifiers": {k: v for k, v in _dq_overlay.items()},
        "review": {k: v for k, v in _review_overlay.items()},
    }
    RUNTIME_FILE.write_text(json.dumps(snap, indent=2, ensure_ascii=False) + "\n")


def _clear_runtime() -> None:
    if RUNTIME_FILE.exists():
        RUNTIME_FILE.unlink()


def all_records() -> dict[str, dict]:
    """Every counterparty record, keyed by id. Seeds on first call.

    Records carrying an operator-added finding or attestation are returned as a shallow
    copy, so callers never see the fixture object itself mutated.
    """
    if not _records:
        load()
    if not _dq_overlay and not _review_overlay:
        return _records
    out = {}
    for cid, rec in _records.items():
        rec = dict(rec)
        if cid in _dq_overlay:
            rec["disqualifier_candidates"] = _dq_overlay[cid]
        if cid in _review_overlay:
            review = dict(rec.get("review", {}))
            review.update(_review_overlay[cid])
            rec["review"] = review
        out[cid] = rec
    return out


def get(cid: str) -> dict | None:
    """One record by id, or None."""
    return all_records().get(cid)


def is_fixture(cid: str) -> bool:
    """True when the id is a seeded fixture (read-only); False for runtime records."""
    all_records()
    return cid in _fixture_record_ids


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
    persist()
    return doc


def add(record: dict) -> dict:
    """Add a record produced by a run. Replaces any record with the same id."""
    all_records()  # ensure the seed ran
    _records[record["id"]] = record
    persist()
    return record


def set_disqualifiers(cid: str, candidates: list[dict]) -> dict | None:
    """Replace one record's disqualifier list, without touching the fixture on disk.

    The finding lives in the runtime overlay and is re-applied on load, so a restart keeps
    the operator's work and ``reset()`` drops it. Returns the record as it now reads, or
    None when the id is unknown.
    """
    if get(cid) is None:
        return None
    _dq_overlay[cid] = list(candidates)
    persist()
    return get(cid)


def delete(cid: str) -> bool:
    """Remove a runtime record and its evidence. Fixtures are read-only; only the runtime
    delta can be deleted. Returns True when a runtime record was removed."""
    all_records()
    if cid not in _records or cid in _fixture_record_ids:
        return False
    rec = _records.pop(cid)
    for eid in rec.get("document_ids", []):
        if eid not in _fixture_evidence_ids:
            _evidence.pop(eid, None)
    _dq_overlay.pop(cid, None)
    _review_overlay.pop(cid, None)
    persist()
    return True


def attest(cid: str, dimension: str, by: str) -> dict | None:
    """Record a named human attestation on one dimension in the runtime overlay.

    The fixture's ``review`` map is untouched; the attestation lives in the runtime
    snapshot and is dropped by ``reset()``. Returns the record as it now reads, or None.
    """
    if get(cid) is None:
        return None
    entry = dict(_review_overlay.get(cid, {}))
    entry[dimension] = {"state": "human_reviewed", "by": by,
                        "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    _review_overlay[cid] = entry
    persist()
    return get(cid)


def verify_disqualifier(cid: str, index: int, by: str) -> dict | None:
    """Mark one disqualifier candidate as verified by a named human.

    The whole candidate list is written to the runtime overlay so a fixture's findings are
    never mutated. Returns the record as it now reads, or None when the id/index is unknown.
    """
    rec = get(cid)
    if rec is None:
        return None
    cands = list(rec.get("disqualifier_candidates") or [])
    if not (0 <= index < len(cands)):
        return None
    cands[index] = {**cands[index], "verified_by": by,
                    "verified_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    _dq_overlay[cid] = cands
    persist()
    return get(cid)


def reset() -> None:
    """Return to the seeded fixtures, drop corrections, and clear the runtime delta."""
    load()
    _corrections.clear()
    _dq_overlay.clear()
    _review_overlay.clear()
    _clear_runtime()


def add_correction(entry: dict) -> None:
    """Log a correction against a record."""
    _corrections.append(entry)
    persist()


def corrections() -> list[dict]:
    """Corrections from the global log plus those recorded on each record, newest first."""
    out = list(_corrections)
    for rec in all_records().values():
        for c in rec.get("corrections", []):
            out.append({**c, "counterparty": rec["id"], "legal_name": rec["legal_name"]})
    out.sort(key=lambda e: e.get("date", ""), reverse=True)
    return out


load()
_load_runtime()
