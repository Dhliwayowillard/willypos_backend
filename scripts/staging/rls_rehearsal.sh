#!/usr/bin/env bash
# D13 rehearsal (staging only): run the backend tests as an ordinary database
# role with row-level security forced on every business table.
#
#   bash scripts/staging/rls_rehearsal.sh [test labels...]
#
# Creates the role willypos_rls_app once (LOGIN, CREATEDB, not superuser, no
# BYPASSRLS). Its generated password is kept in
# /home/willy/willypos-backups/rls-rehearsal/rls.env (mode 600), never printed.
# Never points at production: the staging env refuses database names without "staging".
set -euo pipefail
B="$(cd "$(dirname "$0")/../.." && pwd)"; cd "$B"
SECRET_DIR=/home/willy/willypos-backups/rls-rehearsal
SECRET="$SECRET_DIR/rls.env"
set -a; source <(grep -E '^(DB_USER|DB_PASSWORD|DB_HOST|DB_PORT)=' .env); set +a
ADMIN_USER="$DB_USER"; export PGPASSWORD="$DB_PASSWORD"
PSQL="psql -h ${DB_HOST:-localhost} -p ${DB_PORT:-5432} -U $ADMIN_USER -d postgres -v ON_ERROR_STOP=1 -At"
if [ ! -f "$SECRET" ]; then
  umask 077
  PW="$(python3 -c 'import secrets; print(secrets.token_urlsafe(24))')"
  printf 'RLS_DB_PASSWORD=%s\n' "$PW" > "$SECRET"
fi
source "$SECRET"
if [ "$($PSQL -c "select 1 from pg_roles where rolname='willypos_rls_app'")" != "1" ]; then
  $PSQL -c "CREATE ROLE willypos_rls_app LOGIN CREATEDB NOSUPERUSER NOBYPASSRLS PASSWORD '$RLS_DB_PASSWORD'" >/dev/null
else
  $PSQL -c "ALTER ROLE willypos_rls_app LOGIN CREATEDB NOSUPERUSER NOBYPASSRLS PASSWORD '$RLS_DB_PASSWORD'" >/dev/null
fi
$PSQL -c "select 'role willypos_rls_app: superuser=' || rolsuper || ' bypassrls=' || rolbypassrls from pg_roles where rolname='willypos_rls_app'"
source scripts/staging/staging_env.sh >/dev/null
# The staging env queues Celery tasks in memory, where they never run; the normal
# test setup has no broker, so the code falls back to doing the work at once.
# Use the normal setup so results are comparable with an ordinary test run.
export CELERY_BROKER_URL=redis://127.0.0.1:6379/0 CELERY_RESULT_BACKEND=redis://127.0.0.1:6379/0
export DB_USER=willypos_rls_app DB_PASSWORD="$RLS_DB_PASSWORD" RLS_REHEARSAL=True
unset PGPASSWORD
echo "Running tests as willypos_rls_app with RLS_REHEARSAL=True (test database of $DB_NAME)"
exec venv/bin/python manage.py test --noinput "$@"
