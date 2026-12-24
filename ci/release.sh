#!/usr/bin/env bash
# Run at repository root with Python 3.11+, npm and git. No publication.
set -euo pipefail
umask 022
unset PYTHONPATH
out=${1:?new absolute directory outside the checkout}
[[ $out = /* && ! -e "$out" ]]
mkdir -p "$out"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
export SOURCE_DATE_EPOCH=$(git log -1 --format=%ct)
export TZ=UTC PYTHONHASHSEED=0
version=$(python -m ci.versions)
git archive --format=tar --prefix=SafeLedger/ HEAD | gzip -n > "$out/SafeLedger-$version-deploy.tar.gz"
python -m venv "$work/build"
builder="$work/build/bin/python"
"$builder" -m pip install build==1.6.1 setuptools==84.2.1 twine==7.0.0
for pass in first second; do
  build="$work/$pass"
  mkdir -p "$build/dist"
  tar xzf "$out/SafeLedger-$version-deploy.tar.gz" -C "$build"
  (
    cd "$build/SafeLedger"
    for required in contracts/scenario.json ci/contract.py examples/merchant/merchant.ts sdk/typescript/package-lock.json alembic.ini app/db/reconcile.sql; do test -s "$required"; done
    test "$("$builder" -m ci.versions)" = "$version"
    "$builder" ci/adapter.py "$build/adapter"
    for src in . sdk/python engine "$build/adapter"; do
      "$builder" -m build --no-isolation --outdir "$build/dist" "$src"
    done
    "$builder" ci/normalize_sdist.py "$build/dist"/*.tar.gz
    "$builder" -m twine check --strict "$build/dist"/*.whl "$build/dist"/*.tar.gz
    cd sdk/typescript
    npm ci --ignore-scripts --no-audit --no-fund
    npm run build
    npm pack --ignore-scripts --pack-destination "$build/dist"
  )
done
diff -qr "$work/first/dist" "$work/second/dist"
cp "$work/first/dist/"* "$out/"
src="$work/first/SafeLedger"
cd "$work"
for type in whl tar.gz; do
  python -m venv "$work/env-$type"
  py="$work/env-$type/bin/python"
  "$py" -m pip install --no-deps "$out"/safeledger_engine-*."$type"
  "$py" -I -c 'from safeledger_engine import Engine, MemoryStore, Transfer, HoldStore, RecoveryStore; from safeledger_engine.records import encode, decode'
  "$py" -m pip install -c "$src/requirements-runtime.txt" "$out"/safeledger_postgres-*."$type"
  "$py" -I -c 'from safeledger_postgres import Actor, PostgresStore, transaction; from importlib.util import find_spec; assert find_spec("fastapi") is None'
  "$py" -m pip install -c "$src/requirements-runtime.txt" "$out"/safeledger_client-*."$type"
  "$py" -c 'from safeledger import Client, UnknownOutcome; assert hasattr(Client,"capture_receipt")'
  "$py" -m pip install -c "$src/requirements-runtime.txt" "$out"/safeledger-*."$type"
  "$py" -m pip check
  ENV=production SECRET_KEY="$(openssl rand -hex 32)" DATABASE_URL=postgresql+asyncpg://localhost/offline \
    "$py" - "$version" > "$type.json" <<'PY'
import json,sys
from importlib.metadata import version
from app.embedded import PostgresStore
from app.main import app
from app.maintenance import SCAN
from app.engine import post
assert version("safeledger")==version("safeledger-client")==version("safeledger-engine")==version("safeledger-postgres")==app.version==sys.argv[1]
assert "/api/v1/transfers/receipt" in app.openapi()["paths"]
print(json.dumps(app.openapi(),sort_keys=True,indent=2))
PY
done
cmp whl.json tar.gz.json
cp whl.json "$out/openapi.json"
(
  cd "$src"
  ENV=production SECRET_KEY="$(openssl rand -hex 32)" DATABASE_URL=postgresql+asyncpg://localhost/offline \
    "$py" -c 'from app.embedded import PostgresStore
from app.main import app; import json; print(json.dumps(app.openapi(),sort_keys=True,indent=2))' > "$work/source.json"
)
cmp whl.json source.json
(cd "$src" && ENV=production SECRET_KEY="$(openssl rand -hex 32)" DATABASE_URL=postgresql+asyncpg://localhost/offline "$py" -m ci.contract)
mkdir consumer
cd consumer
npm install --offline --no-fund --no-audit --ignore-scripts "$out"/*.tgz
node --input-type=module -e 'import {Client,money,parseTransfer} from "safeledger-reference"; if (typeof parseTransfer !== "function" || !Client.prototype.captureReceipt || !Client.prototype.hold || !Client.prototype.receipt || money("1.20") !== "1.20") process.exit(1)'
cd "$out"
shasum -a 256 *.whl *.tar.gz *.tgz openapi.json > SHA256SUMS
shasum -a 256 -c SHA256SUMS
