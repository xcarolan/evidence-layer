"""Named operators. One workspace, several people, no shared admin key.

Passwords are stored as scrypt hashes. The cookie carries a random token; the
database stores only its SHA-256. A missing ``DATABASE_URL`` means this module
is unused and the demo keeps the single admin key.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from . import db

COOKIE = "evidence_session"
_SESSION_DAYS = 14


def _hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.scrypt(password.encode(), salt=salt.encode(), n=2**14, r=8, p=1)
    return f"scrypt${salt}${digest.hex()}"


def _password_matches(password: str, stored: str) -> bool:
    try:
        scheme, salt, digest = stored.split("$", 2)
    except ValueError:
        return False
    if scheme != "scrypt":
        return False
    candidate = _hash_password(password, salt)
    return secrets.compare_digest(candidate, f"scrypt${salt}${digest}")


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def count() -> int:
    if not db.enabled():
        return 0
    return db.count_operators()


def create(email: str, name: str, password: str) -> dict:
    """Insert an operator. Email is stored lowercase."""
    operator_id = uuid.uuid4().hex
    email = email.strip().lower()
    db.insert_operator(operator_id, email, name.strip(), _hash_password(password))
    return {"id": operator_id, "email": email, "name": name.strip()}


def bootstrap() -> None:
    """Create the first operator from the environment when the table is empty.

    No default password ships with the image. If the variables are unset, the
    table stays empty and mutating routes fail closed.
    """
    if not db.enabled() or count():
        return
    email = os.getenv("EVIDENCE_BOOTSTRAP_EMAIL", "").strip()
    password = os.getenv("EVIDENCE_BOOTSTRAP_PASSWORD", "")
    if not email or not password:
        return
    name = os.getenv("EVIDENCE_BOOTSTRAP_NAME", "").strip() or email.split("@", 1)[0]
    create(email, name, password)


def authenticate(email: str, password: str) -> dict | None:
    row = db.operator_by_email((email or "").strip().lower())
    if not row or not _password_matches(password or "", row["password_hash"]):
        return None
    return {"id": row["id"], "email": row["email"], "name": row["name"]}


def start_session(operator_id: str) -> str:
    token = secrets.token_urlsafe(32)
    expires = datetime.now(timezone.utc) + timedelta(days=_SESSION_DAYS)
    db.insert_session(_token_hash(token), operator_id, expires)
    return token


def end_session(token: str) -> None:
    if token:
        db.delete_session(_token_hash(token))


def from_request(request) -> dict | None:
    token = request.cookies.get(COOKIE)
    if not token or not db.enabled():
        return None
    return db.operator_for_session(_token_hash(token))
