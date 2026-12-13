#!/bin/sh
# Start a local PostgreSQL 16 cluster for the QA gate: TCP 127.0.0.1, SCRAM password auth.
# CI does not need this script (the workflow uses the postgres:16.4 service container).
set -eu
cd "$(dirname "$0")/.."

BASE=${PG_BASE:-$PWD/.pg}
PORT=${PG_PORT:-55802}
DB=${PG_DB:-qa_3067_gate_d}
DB_USER=${PG_USER:-postgres}
PASS=${PG_PASSWORD:-poc_local_pw}
SOCK="$BASE/sock"

mkdir -p "$BASE"

if [ -z "${PG_BIN:-}" ]; then
  if command -v pg_config >/dev/null 2>&1; then
    PG_BIN=$(pg_config --bindir)
    PG_LIB=$(pg_config --libdir)
  else
    PG_BIN=${PG_HOME:-/usr/lib/postgresql/16}/bin
    PG_LIB=${PG_HOME:-/usr/lib/postgresql/16}/lib
  fi
fi
PG_LIB=${PG_LIB:-}
if [ ! -x "$PG_BIN/pg_ctl" ]; then
  echo "postgres: pg_ctl not found (set PG_BIN to a PostgreSQL 16 bin directory)" >&2
  exit 1
fi
echo "$PG_BIN" > "$BASE/pg_bin"
export LD_LIBRARY_PATH="$PG_LIB${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"

if "$PG_BIN/pg_ctl" -D "$BASE/data" status >/dev/null 2>&1; then
  echo "postgres: already running on port $PORT"
else
  mkdir -p "$SOCK"
  if [ ! -s "$BASE/data/PG_VERSION" ]; then
    rm -rf "$BASE/data"
    mkdir -p "$BASE/data"
    if [ -n "${PG_TEMPLATE:-}" ] && [ -s "$PG_TEMPLATE/PG_VERSION" ]; then
      # fast local bootstrap from an already initialised 16.x data directory
      cp -a "$PG_TEMPLATE/." "$BASE/data/"
    else
      "$PG_BIN/initdb" -D "$BASE/data" -U "$DB_USER" -A trust -E UTF8 --locale=C >/dev/null
    fi
    chmod 700 "$BASE/data"
  fi
  rm -f "$BASE/data/postmaster.pid"
  cat > "$BASE/data/pg_hba.conf" <<'HBA'
local   all             all                                     trust
host    all             all             127.0.0.1/32            trust
host    all             all             ::1/128                 trust
HBA
  "$PG_BIN/pg_ctl" -D "$BASE/data" -o "-p $PORT -k $SOCK -c listen_addresses=127.0.0.1 \
    -c fsync=off -c max_connections=100 -c password_encryption=scram-sha-256" \
    -l "$BASE/server.log" -w -t 60 start >/dev/null
fi

# Trusted bootstrap: set the password and create the database.
python3 - "$PORT" "$DB_USER" "$PASS" "$DB" <<'PY'
import sys

import psycopg
from psycopg import sql

port, user, password, db = sys.argv[1:5]
with psycopg.connect(host="127.0.0.1", port=port, user=user, dbname="postgres", autocommit=True) as conn:
    conn.execute(sql.SQL("ALTER ROLE {} WITH PASSWORD {}").format(sql.Identifier(user), sql.Literal(password)))
    if not conn.execute("select 1 from pg_database where datname = %s", (db,)).fetchone():
        conn.execute(f'CREATE DATABASE "{db}"')
PY

# From here on the client must authenticate with the password (SCRAM), like production.
cat > "$BASE/data/pg_hba.conf" <<'HBA'
local   all             all                                     trust
host    all             all             127.0.0.1/32            scram-sha-256
host    all             all             ::1/128                 scram-sha-256
HBA
PGPASSWORD="$PASS" python3 - "$PORT" "$DB_USER" "$PASS" "$DB" <<'PY'
import sys

import psycopg

port, user, password, db = sys.argv[1:5]
with psycopg.connect(host="127.0.0.1", port=port, user=user, password=password,
                     dbname="postgres", autocommit=True) as conn:
    conn.execute("SELECT pg_reload_conf()")
with psycopg.connect(host="127.0.0.1", port=port, user=user, password=password, dbname=db) as conn:
    print("postgres:", conn.execute("select version()").fetchone()[0])
PY
