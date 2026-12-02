"""Test isolation.

The suite must never depend on ambient credentials, and must never spend money. An
exported API key in the developer's shell previously flipped the runner into live mode
mid-test — so keys are scrubbed for every test here, and a test that wants the live path
has to opt in explicitly with monkeypatch.

Persistence is redirected to a throwaway directory the same way: a test must never write
to the repository's real ``data/runtime.json`` or ``data/state.json``.
"""

import os
import tempfile

import pytest

# Set before any test module imports `app.store` / `app.main`, so their runtime and
# state files resolve to a per-session temp dir rather than the repo's `data/`.
os.environ["EVIDENCE_PERSIST_DIR"] = tempfile.mkdtemp(prefix="evidence-layer-test-")

# The demo suite stays on the JSON snapshot. Postgres tests opt in with
# EVIDENCE_TEST_DATABASE_URL and must not inherit a developer's DATABASE_URL —
# that URL may point at a database the tests would empty.
os.environ.pop("DATABASE_URL", None)

_PROVIDER_VARS = ("OPENROUTER_API_KEY", "ANTHROPIC_API_KEY", "EVIDENCE_PROVIDER",
                  "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY")


@pytest.fixture(autouse=True)
def no_ambient_credentials(monkeypatch):
    for var in _PROVIDER_VARS:
        monkeypatch.delenv(var, raising=False)
    yield
