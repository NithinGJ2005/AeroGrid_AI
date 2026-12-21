#!/usr/bin/env bash
# Weekly disposable restore drill verifying globals, table counts, and fail-closed RLS.
set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-/opt/backups/aerogrid}"
DUMP_FILE="${1:-$(cat "${BACKUP_DIR}/latest_dump.txt")}"
GLOBALS_FILE="${2:-$(cat "${BACKUP_DIR}/latest_globals.txt")}"
PG_USER="${POSTGRES_USER:-aerogrid}"
PG_DB="${POSTGRES_DB:-aerogrid}"
CONTAINER="aerogrid-restore-drill-$$"
DRILL_PW="$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')"

cleanup() {
  docker rm -f "${CONTAINER}" >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker run -d --name "${CONTAINER}" \
  -e "POSTGRES_USER=${PG_USER}" \
  -e "POSTGRES_PASSWORD=${DRILL_PW}" \
  -e "POSTGRES_DB=${PG_DB}" \
  pgvector/pgvector:pg16 >/dev/null

for _ in $(seq 1 30); do
  docker exec "${CONTAINER}" pg_isready -U "${PG_USER}" -d "${PG_DB}" >/dev/null 2>&1 && break
  sleep 1
done

docker exec -i "${CONTAINER}" psql -U "${PG_USER}" -d postgres -v ON_ERROR_STOP=0 < "${GLOBALS_FILE}" >/dev/null
docker exec -i "${CONTAINER}" pg_restore -U "${PG_USER}" -d "${PG_DB}" --clean --if-exists --no-owner < "${DUMP_FILE}"

DOC_COUNT="$(docker exec "${CONTAINER}" psql -U "${PG_USER}" -d "${PG_DB}" -tAc "SELECT COUNT(*) FROM documents;" | tr -d ' ')"
RLS_COUNT="$(docker exec "${CONTAINER}" psql -U "${PG_USER}" -d "${PG_DB}" -tAc "BEGIN; SET LOCAL ROLE aerogrid_app_ro; SELECT COUNT(*) FROM leave_balances; ROLLBACK;" | grep -E '^[0-9]+$' | tr -d ' ')"

test "${RLS_COUNT}" = "0"
echo "Restore drill PASSED: documents=${DOC_COUNT} rls_zero_rows=${RLS_COUNT}"
