#!/usr/bin/env bash
# Start the demo locally. Requires Python 3.10+ and nothing else:
# no API keys, no database, no network access.
set -euo pipefail
cd "$(dirname "$0")"

PY="${PYTHON:-python3}"
if ! command -v "$PY" >/dev/null 2>&1; then
  echo "python3 not found. Set PYTHON=/path/to/python3 and retry." >&2
  exit 1
fi

if [ ! -d .venv ]; then
  echo "→ creating .venv"
  "$PY" -m venv .venv
fi
# shellcheck disable=SC1091
. .venv/bin/activate

echo "→ installing dependencies (first run only)"
python -m pip install -q --disable-pip-version-check -r backend/requirements.txt

export EVIDENCE_ADMIN_KEY="${EVIDENCE_ADMIN_KEY:-dev-key-change-me}"
PORT="${PORT:-8080}"

# Fail with something readable if the port is taken — uvicorn's errno dump is not
# helpful to someone who just wants to look at the demo.
if command -v lsof >/dev/null 2>&1 && lsof -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "Port $PORT is already in use. Either stop that process, or:" >&2
  echo "    PORT=8081 ./run.sh" >&2
  exit 1
fi

echo
echo "  Evidence Layer  ·  http://127.0.0.1:$PORT"
echo "  stop with Ctrl-C"
echo
exec python -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" --app-dir backend
