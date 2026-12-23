#!/usr/bin/env bash
set -euo pipefail
target=${1:?empty absolute directory}
bash ci/node.sh "$target"
cp examples/merchant/{merchant.ts,package.json,package-lock.json} "$target/"
cd "$target"
npm ci --offline --ignore-scripts --no-fund --no-audit
npm install --offline --ignore-scripts --no-fund --no-audit --no-save ./sdk/*.tgz
./node_modules/.bin/tsc --strict --module NodeNext --target ES2022 --outDir dist merchant.ts
