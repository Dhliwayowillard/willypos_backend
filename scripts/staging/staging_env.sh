# Source this file before running anything against the staging database:
#   source backend/scripts/staging/staging_env.sh
#
# Exported variables take precedence over backend/.env (python-dotenv never
# overrides variables that are already set). DB_USER, DB_PASSWORD and DB_PORT
# still come from .env, so the local PostgreSQL account is used.

export WILLYPOS_STAGING=1
export DB_NAME="${STAGING_DB_NAME:-willypos_multitenant_staging}"
export DB_HOST=127.0.0.1

# No outbound side effects: e-mail is kept in memory, Celery tasks go to an
# in-memory broker that no worker reads, and nothing is served publicly.
export EMAIL_BACKEND=django.core.mail.backends.locmem.EmailBackend
export EMAIL_HOST=invalid.localhost
export CELERY_BROKER_URL=memory://
export CELERY_RESULT_BACKEND=cache+memory://
export LICENSE_ENFORCEMENT_ENABLED=false
export SYNC_V1_ENABLED=false
export DEBUG=false
export ALLOWED_HOSTS=127.0.0.1,localhost
export HTTPS_ENABLED=false

case "$DB_NAME" in
  *staging*) ;;
  *) echo "Refusing: staging database name must contain 'staging' (got $DB_NAME)" >&2; return 1 2>/dev/null || exit 1 ;;
esac
echo "Staging environment: database $DB_NAME on $DB_HOST, side effects disabled."
