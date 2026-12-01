-- Reference deployment. Applied once on startup. Statements are idempotent.
-- Versions are append-only: a change inserts a row, it does not update one.

CREATE TABLE IF NOT EXISTS schema_migrations (
    version text PRIMARY KEY,
    applied_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS operators (
    id text PRIMARY KEY,
    email text NOT NULL UNIQUE,
    name text NOT NULL,
    password_hash text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS sessions (
    id text PRIMARY KEY,
    operator_id text NOT NULL REFERENCES operators (id) ON DELETE CASCADE,
    expires_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS evidence (
    id text PRIMARY KEY,
    body jsonb NOT NULL,
    source text NOT NULL CHECK (source IN ('fixture', 'runtime')),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS record_versions (
    id bigserial PRIMARY KEY,
    record_id text NOT NULL,
    version integer NOT NULL,
    body jsonb NOT NULL,
    actor text,
    reason text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (record_id, version)
);

CREATE INDEX IF NOT EXISTS record_versions_latest
    ON record_versions (record_id, version DESC);

CREATE TABLE IF NOT EXISTS attestations (
    id bigserial PRIMARY KEY,
    record_id text NOT NULL,
    dimension text NOT NULL,
    operator_name text NOT NULL,
    operator_id text REFERENCES operators (id) ON DELETE SET NULL,
    note text,
    at text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS corrections (
    id bigserial PRIMARY KEY,
    record_id text,
    body jsonb NOT NULL,
    actor text,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS publication_events (
    id bigserial PRIMARY KEY,
    suspended boolean NOT NULL,
    reason text,
    at text,
    actor text,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS specs (
    id text PRIMARY KEY,
    body jsonb NOT NULL,
    live boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS jobs (
    id text PRIMARY KEY,
    body jsonb NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
