#!/usr/bin/env bash
# Idempotent 1-command turnkey bootstrapper for single-host Docker Compose deployments.
set -euo pipefail

COMPOSE_FILE="${COMPOSE_FILE:-deploy/docker-compose.yml}"
ENV_FILE="${ENV_FILE:-.env}"
PROFILES="${PROFILES:-}"

if [ ! -f "${ENV_FILE}" ]; then
  echo "ERROR: ${ENV_FILE} not found. Copy .env.example and set required secrets first." >&2
  exit 1
fi

PROFILE_ARGS=()
for p in ${PROFILES}; do
  PROFILE_ARGS+=(--profile "${p}")
done

echo "[1/4] Validating Compose configuration..."
docker compose --env-file "${ENV_FILE}" -f "${COMPOSE_FILE}" "${PROFILE_ARGS[@]}" config --quiet

echo "[2/4] Starting AeroGrid AI services..."
docker compose --env-file "${ENV_FILE}" -f "${COMPOSE_FILE}" "${PROFILE_ARGS[@]}" up -d

echo "[3/4] Running Alembic migrations and idempotent RLS policies..."
docker compose --env-file "${ENV_FILE}" -f "${COMPOSE_FILE}" exec -T app alembic upgrade head
PG_USER="$(grep -E '^POSTGRES_USER=' "${ENV_FILE}" | cut -d= -f2- || echo aerogrid)"
PG_DB="$(grep -E '^POSTGRES_DB=' "${ENV_FILE}" | cut -d= -f2- || echo aerogrid)"
docker compose --env-file "${ENV_FILE}" -f "${COMPOSE_FILE}" exec -T postgres \
  psql -U "${PG_USER:-aerogrid}" -d "${PG_DB:-aerogrid}" -v ON_ERROR_STOP=1 < app/db/schema/postgres_rls.sql

echo "[4/4] Verifying health endpoint..."
docker compose --env-file "${ENV_FILE}" -f "${COMPOSE_FILE}" exec -T app curl -sf http://127.0.0.1:8000/health/live
echo ""
echo "AeroGrid AI turnkey deployment is up and healthy."
