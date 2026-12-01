"""Postgres for the reference deployment.

Absent when ``DATABASE_URL`` is unset: the process keeps the JSON snapshot and
never opens a connection. When it is set, versions are appended and fixture
files stay read-only.
"""

from __future__ import annotations

import os
from pathlib import Path

_SQL = Path(__file__).resolve().parents[1] / "sql" / "001_init.sql"


def enabled() -> bool:
    """True when this process should use Postgres."""
    return bool(os.getenv("DATABASE_URL"))


def _connect():
    import psycopg

    return psycopg.connect(os.environ["DATABASE_URL"], autocommit=True)


def _statements(script: str) -> list[str]:
    return [chunk.strip() for chunk in script.split(";") if chunk.strip()]


def migrate() -> None:
    """Apply the idempotent schema. Safe to call on every boot."""
    script = _SQL.read_text()
    with _connect() as conn:
        for statement in _statements(script):
            conn.execute(statement)
        conn.execute(
            "INSERT INTO schema_migrations (version) VALUES (%s) ON CONFLICT DO NOTHING",
            ("001",),
        )


def ping() -> None:
    with _connect() as conn:
        conn.execute("SELECT 1")


def _jsonb(value):
    from psycopg.types.json import Jsonb

    return Jsonb(value)


def wipe_runtime() -> None:
    """Drop operator-produced rows. Fixture seeds and accounts stay."""
    with _connect() as conn:
        conn.execute("DELETE FROM jobs")
        conn.execute("DELETE FROM specs")
        conn.execute("DELETE FROM attestations")
        conn.execute("DELETE FROM corrections")
        conn.execute("DELETE FROM record_versions WHERE reason <> 'seed'")
        conn.execute("DELETE FROM evidence WHERE source = 'runtime'")


def wipe_all() -> None:
    """Empty every table. Tests use this to start from the fixture seed."""
    with _connect() as conn:
        conn.execute("DELETE FROM sessions")
        conn.execute("DELETE FROM jobs")
        conn.execute("DELETE FROM specs")
        conn.execute("DELETE FROM attestations")
        conn.execute("DELETE FROM corrections")
        conn.execute("DELETE FROM publication_events")
        conn.execute("DELETE FROM record_versions")
        conn.execute("DELETE FROM evidence")
        conn.execute("DELETE FROM operators")


def seed_evidence(doc: dict) -> None:
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO evidence (id, body, source)
            VALUES (%s, %s, 'fixture')
            ON CONFLICT (id) DO NOTHING
            """,
            (doc["id"], _jsonb(doc)),
        )


def seed_record(record: dict) -> None:
    """Insert version 1 for a fixture, once. Later versions are never rewritten."""
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO record_versions (record_id, version, body, actor, reason)
            SELECT %s, 1, %s, 'fixture', 'seed'
            WHERE NOT EXISTS (
                SELECT 1 FROM record_versions WHERE record_id = %s
            )
            """,
            (record["id"], _jsonb(record), record["id"]),
        )


def append_version(record: dict, reason: str, actor: str | None = None) -> int:
    """Append the next version of a record. Returns the version number."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) FROM record_versions WHERE record_id = %s",
            (record["id"],),
        ).fetchone()
        version = int(row[0]) + 1
        conn.execute(
            """
            INSERT INTO record_versions (record_id, version, body, actor, reason)
            VALUES (%s, %s, %s, %s, %s)
            """,
            (record["id"], version, _jsonb(record), actor, reason),
        )
        return version


def latest_records() -> dict[str, dict]:
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT DISTINCT ON (record_id) record_id, body, reason
            FROM record_versions
            ORDER BY record_id, version DESC
            """
        ).fetchall()
    return {record_id: body for record_id, body, reason in rows if reason != "delete"}


def record_ids() -> list[str]:
    """Every id that has ever had a version, deleted records included."""
    with _connect() as conn:
        rows = conn.execute("SELECT DISTINCT record_id FROM record_versions").fetchall()
    return [row[0] for row in rows]


def upsert_runtime_evidence(doc: dict) -> None:
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO evidence (id, body, source)
            VALUES (%s, %s, 'runtime')
            ON CONFLICT (id) DO UPDATE SET body = EXCLUDED.body
            WHERE evidence.source = 'runtime'
            """,
            (doc["id"], _jsonb(doc)),
        )


def runtime_evidence() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT body FROM evidence WHERE source = 'runtime' ORDER BY id"
        ).fetchall()
    return [row[0] for row in rows]


def insert_correction(entry: dict, actor: str | None = None) -> None:
    with _connect() as conn:
        conn.execute(
            "INSERT INTO corrections (record_id, body, actor) VALUES (%s, %s, %s)",
            (entry.get("counterparty") or entry.get("record_id"), _jsonb(entry), actor),
        )


def list_corrections() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT body FROM corrections ORDER BY id"
        ).fetchall()
    return [row[0] for row in rows]


def insert_attestation(record_id: str, dimension: str, operator_name: str,
                       operator_id: str | None, note: str | None, at: str) -> None:
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO attestations
                (record_id, dimension, operator_name, operator_id, note, at)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (record_id, dimension, operator_name, operator_id, note, at),
        )


def insert_publication(event: dict) -> None:
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO publication_events (suspended, reason, at, actor)
            VALUES (%s, %s, %s, %s)
            """,
            (bool(event.get("suspended")), event.get("reason"), event.get("at"), event.get("actor")),
        )


def list_publication() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT suspended, reason, at, actor
            FROM publication_events
            ORDER BY id
            """
        ).fetchall()
    return [
        {"suspended": suspended, "reason": reason, "at": at, "actor": actor}
        for suspended, reason, at, actor in rows
    ]


def save_job(job: dict) -> None:
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO jobs (id, body, updated_at)
            VALUES (%s, %s, now())
            ON CONFLICT (id) DO UPDATE SET body = EXCLUDED.body, updated_at = now()
            """,
            (job["id"], _jsonb(job)),
        )


def load_jobs() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT body FROM jobs ORDER BY updated_at"
        ).fetchall()
    return [row[0] for row in rows]


def save_spec(spec: dict) -> None:
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO specs (id, body, live)
            VALUES (%s, %s, %s)
            ON CONFLICT (id) DO UPDATE SET body = EXCLUDED.body, live = EXCLUDED.live
            """,
            (spec["id"], _jsonb(spec), bool(spec.get("live"))),
        )


def load_specs() -> list[dict]:
    with _connect() as conn:
        rows = conn.execute("SELECT body FROM specs ORDER BY created_at").fetchall()
    return [row[0] for row in rows]


def delete_spec(spec_id: str) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM specs WHERE id = %s", (spec_id,))


def clear_jobs_and_specs() -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM jobs")
        conn.execute("DELETE FROM specs")


def count_operators() -> int:
    with _connect() as conn:
        row = conn.execute("SELECT COUNT(*) FROM operators").fetchone()
    return int(row[0])


def insert_operator(operator_id: str, email: str, name: str, password_hash: str) -> None:
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO operators (id, email, name, password_hash)
            VALUES (%s, %s, %s, %s)
            """,
            (operator_id, email, name, password_hash),
        )


def operator_by_email(email: str) -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT id, email, name, password_hash FROM operators WHERE email = %s",
            (email,),
        ).fetchone()
    if not row:
        return None
    return {"id": row[0], "email": row[1], "name": row[2], "password_hash": row[3]}


def operator_by_id(operator_id: str) -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT id, email, name FROM operators WHERE id = %s",
            (operator_id,),
        ).fetchone()
    if not row:
        return None
    return {"id": row[0], "email": row[1], "name": row[2]}


def insert_session(token_hash: str, operator_id: str, expires_at) -> None:
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO sessions (id, operator_id, expires_at)
            VALUES (%s, %s, %s)
            """,
            (token_hash, operator_id, expires_at),
        )


def delete_session(token_hash: str) -> None:
    with _connect() as conn:
        conn.execute("DELETE FROM sessions WHERE id = %s", (token_hash,))


def operator_for_session(token_hash: str) -> dict | None:
    with _connect() as conn:
        row = conn.execute(
            """
            SELECT o.id, o.email, o.name
            FROM sessions s
            JOIN operators o ON o.id = s.operator_id
            WHERE s.id = %s AND s.expires_at > now()
            """,
            (token_hash,),
        ).fetchone()
    if not row:
        return None
    return {"id": row[0], "email": row[1], "name": row[2]}
