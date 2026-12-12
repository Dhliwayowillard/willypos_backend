#!/usr/bin/env bash
# Restore a production dump into the isolated local staging database.
#
#   restore_staging.sh /home/willy/willypos-backups/<dir>/production.dump [--replace]
#
# Safety:
#   * The target is always the staging database (name must contain "staging"),
#     never the development database named in backend/.env.
#   * An existing staging database is only replaced with --replace.
#   * The dump's SHA-256 must match <dump>.sha256 when that file exists.
#   * The dump is listed (readability check) before anything is created.
#   * Ownership and grants from production are not restored.
#   * Nothing is printed from the data itself.
set -euo pipefail

DUMP="${1:?usage: restore_staging.sh <dump file> [--replace]}"
REPLACE="${2:-}"
HERE="$(cd "$(dirname "$0")" && pwd)"
BACKEND="$(cd "$HERE/../.." && pwd)"

# Local connection settings from .env (values are never echoed).
set -a; source <(grep -E '^(DB_USER|DB_PASSWORD|DB_PORT|DB_NAME)=' "$BACKEND/.env"); set +a
DEV_DB="$DB_NAME"
STAGING_DB="${STAGING_DB_NAME:-willypos_multitenant_staging}"
export PGHOST=127.0.0.1 PGPORT="${DB_PORT:-5432}" PGUSER="$DB_USER" PGPASSWORD="$DB_PASSWORD"

[[ "$STAGING_DB" == *staging* ]] || { echo "Refusing: target name must contain 'staging'." >&2; exit 1; }
[[ "$STAGING_DB" != "$DEV_DB" ]] || { echo "Refusing: target is the development database." >&2; exit 1; }
[[ -f "$DUMP" ]] || { echo "Dump not found: $DUMP" >&2; exit 1; }

if [[ -f "$DUMP.sha256" ]]; then
  echo "Checking SHA-256..."
  (cd "$(dirname "$DUMP")" && sha256sum -c "$(basename "$DUMP").sha256")
else
  echo "No $DUMP.sha256 next to the dump; integrity not verified against the source." >&2
fi

echo "Checking the dump is readable..."
ENTRIES=$(pg_restore --list "$DUMP" | grep -c ' TABLE DATA ' || true)
echo "  $ENTRIES tables with data in the dump."
[[ "$ENTRIES" -gt 0 ]] || { echo "Dump has no table data; stopping." >&2; exit 1; }

EXISTS=$(psql -d postgres -tAc "SELECT 1 FROM pg_database WHERE datname = '$STAGING_DB'")
if [[ "$EXISTS" == "1" ]]; then
  [[ "$REPLACE" == "--replace" ]] || { echo "$STAGING_DB exists; pass --replace to rebuild it." >&2; exit 1; }
  echo "Dropping the existing $STAGING_DB (staging only)..."
  dropdb "$STAGING_DB"
fi

createdb "$STAGING_DB"
echo "Restoring into $STAGING_DB..."
pg_restore --dbname="$STAGING_DB" --no-owner --no-privileges --exit-on-error "$DUMP"
echo "Restore finished."
