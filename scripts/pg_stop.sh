#!/bin/sh
# Stop the QA cluster and confirm no postmaster survives.
set -eu
cd "$(dirname "$0")/.."

BASE=${PG_BASE:-$PWD/.pg}
PG_BIN=${PG_BIN:-$(cat "$BASE/pg_bin" 2>/dev/null || true)}
if [ -z "$PG_BIN" ]; then
  if command -v pg_config >/dev/null 2>&1; then
    PG_BIN=$(pg_config --bindir)
  else
    PG_BIN=${PG_HOME:-/usr/lib/postgresql/16}/bin
  fi
fi
"$PG_BIN/pg_ctl" -D "$BASE/data" -m fast stop >/dev/null 2>&1 || true
if [ -f "$BASE/data/postmaster.pid" ]; then
  echo "postgres: postmaster.pid still present" >&2
  exit 1
fi
echo "postgres: stopped"
