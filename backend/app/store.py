"""Record store: fixtures in memory, runtime delta persisted as JSON or Postgres.

The demo seeds from the fixtures on disk and then accepts new records produced by
the run engine. Fixtures are read-only and stay reproducible; the *runtime* delta —
records and evidence added from the console, plus the corrections log — is written
to ``runtime.json`` so a restart keeps the operator's work without touching the
fixtures. ``reset()`` returns to the seeded state and clears the runtime delta.

When ``DATABASE_URL`` is set, that snapshot is Postgres instead. Each change
appends a ``record_versions`` row. The current record is the latest version.
Fixture files are still never written.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

from . import db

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
    """Write the runtime delta — everything not in the fixtures — to disk.

    Postgres writes happen in the mutators themselves, one version at a time,
    so this is a no-op when a database is configured.
    """
    if db.enabled():
        return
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


def _seed_fixtures() -> None:
    for eid in _fixture_evidence_ids:
        db.seed_evidence(_evidence[eid])
    for rid in _fixture_record_ids:
        db.seed_record(_records[rid])


def _overlay_postgres() -> None:
    """Replace the in-memory seed with the latest stored version of each record."""
    for rid, body in db.latest_records().items():
        _records[rid] = body
    for doc in db.runtime_evidence():
        _evidence[doc["id"]] = doc
    _corrections[:] = db.list_corrections()
    _dq_overlay.clear()


def reload_from_database() -> None:
    """Rebuild memory from the fixture files, then overlay Postgres.

    Called on boot. With no database this is the JSON load the demo already does.
    """
    load()
    _corrections.clear()
    _dq_overlay.clear()
    _review_overlay.clear()
    if db.enabled():
        _seed_fixtures()
        _overlay_postgres()
    else:
        _load_runtime()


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
    if db.enabled():
        db.upsert_runtime_evidence(doc)
    else:
        persist()
    return doc


def add(record: dict, actor: str | None = None) -> dict:
    """Add a record produced by a run. Appends a version; does not mutate an old one."""
    all_records()  # ensure the seed ran
    _records[record["id"]] = record
    if db.enabled():
        db.append_version(record, "publish", actor=actor)
    else:
        persist()
    return record


def set_disqualifiers(cid: str, candidates: list[dict], actor: str | None = None) -> dict | None:
    """Replace one record's disqualifier list, without touching the fixture on disk.

    The finding lives in the runtime overlay and is re-applied on load, so a restart keeps
    the operator's work and ``reset()`` drops it. With Postgres the same change is a new
    version whose body carries the list. Returns the record as it now reads, or None when
    the id is unknown.
    """
    rec = get(cid)
    if rec is None:
        return None
    updated = {**rec, "disqualifier_candidates": list(candidates)}
    if db.enabled():
        db.append_version(updated, "disqualifier", actor=actor)
        _records[cid] = updated
        _dq_overlay.pop(cid, None)
        return updated
    _dq_overlay[cid] = list(candidates)
    persist()
    return get(cid)


def delete(cid: str, actor: str | None = None) -> bool:
    """Remove a runtime record. Fixtures are read-only; only runtime records can be
    deleted. Returns True when a runtime record was removed.

    The demo also drops the record's evidence. With Postgres, history is append-only:
    the delete is a new tombstone version, and evidence and ledger rows stay.
    """
    all_records()
    if cid not in _records or cid in _fixture_record_ids:
        return False
    if db.enabled():
        db.append_version(_records[cid], "delete", actor=actor)
        del _records[cid]
        _dq_overlay.pop(cid, None)
        return True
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

    The demo path. The fixture's ``review`` map is untouched; the attestation lives in
    the runtime snapshot and is dropped by ``reset()``. Returns the record as it now
    reads, or None.
    """
    if get(cid) is None:
        return None
    entry = dict(_review_overlay.get(cid, {}))
    entry[dimension] = {"state": "human_reviewed", "by": by,
                        "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    _review_overlay[cid] = entry
    persist()
    return get(cid)


def record_attestation(cid: str, dimension: str, operator_name: str,
                       operator_id: str | None = None, note: str | None = None) -> dict | None:
    """Append a version whose review block names the operator, and a ledger row.

    The Postgres path. Returns None when the record does not exist. The fixture file
    is not written.
    """
    rec = get(cid)
    if rec is None:
        return None
    at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    review = dict(rec.get("review") or {})
    review[dimension] = {"state": "human_reviewed", "by": operator_name, "at": at}
    updated = {**rec, "review": review}
    version = db.append_version(updated, "attestation", actor=operator_name)
    db.insert_attestation(cid, dimension, operator_name, operator_id, note, at)
    _records[cid] = updated
    _dq_overlay.pop(cid, None)
    return {
        "counterparty": cid,
        "dimension": dimension,
        "by": operator_name,
        "at": at,
        "version": version,
    }


def verify_disqualifier(cid: str, index: int, by: str) -> dict | None:
    """Mark one disqualifier candidate as verified by a named human.

    Writes the whole candidate list through ``set_disqualifiers``, so a fixture file is
    never mutated and Postgres gets a new version. Returns the record as it now reads,
    or None when the id/index is unknown.
    """
    rec = get(cid)
    if rec is None:
        return None
    cands = list(rec.get("disqualifier_candidates") or [])
    if not (0 <= index < len(cands)):
        return None
    cands[index] = {**cands[index], "verified_by": by,
                    "verified_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    return set_disqualifiers(cid, cands, actor=by)


def reset() -> None:
    """Return to the seeded fixtures, drop corrections, and clear the runtime delta."""
    if db.enabled():
        db.wipe_runtime()
    load()
    _corrections.clear()
    _dq_overlay.clear()
    _review_overlay.clear()
    if db.enabled():
        _seed_fixtures()
    else:
        _clear_runtime()


def add_correction(entry: dict, actor: str | None = None) -> None:
    """Log a correction against a record."""
    _corrections.append(entry)
    if db.enabled():
        db.insert_correction(entry, actor=actor)
    else:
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
