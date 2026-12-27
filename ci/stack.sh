#!/usr/bin/env bash
# Ephemeral staging smoke test. Never use an existing Compose project.
set -euo pipefail
export COMPOSE_FILE=compose.staging.yml
export COMPOSE_PROJECT_NAME="sltest$(openssl rand -hex 6)"
export IMAGE_TAG="$COMPOSE_PROJECT_NAME"
export SECRET_KEY="$(openssl rand -hex 32)"
export POSTGRES_PASSWORD="$(openssl rand -hex 20)"
export LEDGER_PASSWORD="$(openssl rand -hex 20)"
export OUTBOX_SECRET="$(openssl rand -hex 32)"
export OUTBOX_URL=https://receiver.invalid/events
export API_PORT="${API_PORT:-51848}"
trap 'docker compose down -v --remove-orphans' EXIT
docker compose build migrate
docker compose up --no-build --wait --wait-timeout 150
expected=$(docker image inspect "safeledger:$IMAGE_TAG" --format '{{.Id}}')
for service in api maintenance outbox; do
  container=$(docker compose ps -q "$service")
  actual=$(docker inspect "$container" --format '{{.Image}}')
  test "$actual" = "$expected"
  echo "$service verified $actual"
done
curl -fsS "http://127.0.0.1:$API_PORT/health/ready"
docker compose exec -T api python -c 'import os, importlib.util; assert os.getuid()!=0 and importlib.util.find_spec("pytest") is None'
docker compose exec -T postgres psql -U postgres -d ledger -Atc "SELECT name FROM worker_health ORDER BY name" | diff - <(printf 'maintenance\noutbox\nreconcile\n')
