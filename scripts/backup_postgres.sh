#!/usr/bin/env bash
# Nightly PostgreSQL backup capturing BOTH database dump (-Fc) AND cluster roles (--globals-only).
set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-/opt/backups/aerogrid}"
COMPOSE_FILE="${COMPOSE_FILE:-deploy/docker-compose.yml}"
PG_USER="${POSTGRES_USER:-aerogrid}"
PG_DB="${POSTGRES_DB:-aerogrid}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"

mkdir -p "${BACKUP_DIR}"
DUMP_FILE="${BACKUP_DIR}/${PG_DB}_${STAMP}.pgdump"
GLOBALS_FILE="${BACKUP_DIR}/globals_${STAMP}.sql"

docker compose -f "${COMPOSE_FILE}" exec -T postgres \
  pg_dumpall --globals-only -U "${PG_USER}" > "${GLOBALS_FILE}"

docker compose -f "${COMPOSE_FILE}" exec -T postgres \
  pg_dump -U "${PG_USER}" -d "${PG_DB}" -Fc > "${DUMP_FILE}"

chmod 0600 "${GLOBALS_FILE}" "${DUMP_FILE}"
echo "${DUMP_FILE}" > "${BACKUP_DIR}/latest_dump.txt"
echo "${GLOBALS_FILE}" > "${BACKUP_DIR}/latest_globals.txt"
echo "Backup complete: ${DUMP_FILE} + ${GLOBALS_FILE}"
