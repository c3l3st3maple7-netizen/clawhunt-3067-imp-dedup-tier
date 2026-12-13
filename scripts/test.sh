#!/bin/sh
# QA gate: real PostgreSQL 16.4 (TCP + SCRAM) + ruff + pytest + mypy.
set -eu
cd "$(dirname "$0")/.."
PY=${PYTHON:-python3}
export PG_PORT=${PG_PORT:-55802}
export PG_DB=${PG_DB:-qa_3067_gate_d}
export DATABASE_URL=${DATABASE_URL:-postgresql+psycopg://postgres:poc_local_pw@127.0.0.1:${PG_PORT}/${PG_DB}}
if [ "${SKIP_PG:-0}" != "1" ] && [ -f scripts/pg_start.sh ]; then
  sh scripts/pg_start.sh
  trap 'sh scripts/pg_stop.sh >/dev/null 2>&1 || true' EXIT INT TERM
fi
"$PY" -m ruff check --force-exclude .
"$PY" -m pytest "$@"
"$PY" -m mypy app tests
