#!/usr/bin/env bash
# Run from a clean release checkout using Python 3.11.
set -euo pipefail
out=${1:?Absolute path to an empty asset directory}
test ! -e "$out"
mkdir -p "$out"
root=$PWD
git archive --format=tar.gz --prefix=SafeLedger-0.2.1/ HEAD \
  app ci sdk/python alembic alembic.ini docs pyproject.toml requirements-runtime.txt \
  README.md CHANGELOG.md LICENSE Dockerfile compose.staging.yml .dockerignore .env.example \
  > "$out/SafeLedger-0.2.1-deploy.tar.gz"
tar tzf "$out/SafeLedger-0.2.1-deploy.tar.gz" > "$out/../deploy-files.txt"
grep -qx 'SafeLedger-0.2.1/alembic.ini' "$out/../deploy-files.txt"
grep -qx 'SafeLedger-0.2.1/app/db/reconcile.sql' "$out/../deploy-files.txt"
python -m build --outdir "$out" .
python -m twine check --strict "$out"/safeledger-0.2.1-py3-none-any.whl "$out"/safeledger-0.2.1.tar.gz
cd "$out"
for package in safeledger-0.2.1-py3-none-any.whl safeledger-0.2.1.tar.gz; do
  venv=$(mktemp -d)
  python -m venv "$venv"
  "$venv/bin/python" -m pip install -c "$root/requirements-runtime.txt" "./$package"
  "$venv/bin/python" -m pip check
  ENV=production SECRET_KEY="$(openssl rand -hex 32)" DATABASE_URL=postgresql+asyncpg://localhost/offline \
    "$venv/bin/python" - "$venv/schema.json" <<'PY'
import json, sys
from importlib.metadata import version
from importlib.resources import files
from pathlib import Path
from app.main import app
from app.maintenance import SCAN
from app.outbox import deliver_one
from app.runtime import REVISION

assert version("safeLedger") == app.version == "0.2.1"
assert REVISION == "ce104890ab17"
assert files("app").joinpath("operations/index.html").is_file()
schema = app.openapi()
assert "/api/v1/transfers" in schema["paths"] and "/api/v1/holds" in schema["paths"]
assert not any("simulate" in path for path in schema["paths"])
Path(sys.argv[1]).write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n")
PY
  if test -e openapi.json; then cmp openapi.json "$venv/schema.json"; else cp "$venv/schema.json" openapi.json; fi
done
