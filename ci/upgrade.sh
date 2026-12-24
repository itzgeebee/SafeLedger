#!/usr/bin/env bash
# Disposable loopback PostgreSQL only. Supply the downloaded v0.4.0 asset directory.
set -euo pipefail
old=$(cd "${1:?v0.4.0 asset directory}" && pwd)
(
  cd "$old"
  echo '1bd494fbeb24b6d3abedadb75fcc889e43915a56e8ecafeea4f989a5fa4ed0ad  SHA256SUMS' | shasum -a 256 -c -
  shasum -a 256 -c SHA256SUMS
)
candidate=$(python -m ci.versions)
export PGHOST=127.0.0.1
: "${PGPORT:?Set the local test cluster port}" "${PGUSER:?Set the test database owner}"
[[ $PGPORT =~ ^[0-9]+$ && $PGUSER =~ ^[a-zA-Z0-9_]+$ ]]
unset PGHOSTADDR PGSERVICE PYTHONPATH TENANT_DATABASES DELIVERED_RETENTION_DAYS
export ENV=test SECRET_KEY="$(openssl rand -hex 32)"
work=$(mktemp -d)
created=()
cleanup() {
  for db in "${created[@]}"; do dropdb "$db"; done
  rm -rf "$work"
}
trap cleanup EXIT
base="p11_pilot_$(openssl rand -hex 8)"
for name in "$base" "${base}_restore"; do
  createdb "$name"
  created+=("$name")
done
tar -xzf "$old/SafeLedger-0.4.0-deploy.tar.gz" -C "$work"
python ci/adapter.py "$work/adapter"
for host in old new; do python -m venv "$work/$host"; done
before="$work/old/bin/python"
after="$work/new/bin/python"
"$before" -m pip install -q -c requirements-runtime.txt "$old"/safeledger_{engine,postgres}-0.4.0-*.whl
"$after" -m pip install -q -c requirements-runtime.txt ./engine "$work/adapter"
"$before" -m pip check
"$after" -m pip check
export DATABASE_URL="postgresql+asyncpg://$PGUSER@$PGHOST:$PGPORT/$base"
(cd "$work/SafeLedger" && python -m alembic upgrade head)
python -m ci.pilot seed
"$before" -I ci/host_order.py "$DATABASE_URL" 0.4.0 seed
pg_dump -Fc -f "$work/baseline.dump" "$base"
pg_restore --exit-on-error --no-owner -d "${base}_restore" "$work/baseline.dump"
export DATABASE_URL="${DATABASE_URL}_restore"
pending=6
for stage in upgrade rollback upgrade; do
  if [[ $stage == rollback ]]; then
    "$before" -I ci/host_order.py "$DATABASE_URL" 0.4.0 rollback
  else
    python -m alembic upgrade head
    python -m app.preflight
    "$after" -I ci/host_order.py "$DATABASE_URL" "$candidate" upgrade
  fi
  python -m ci.pilot "$pending"
  pending=0
done
