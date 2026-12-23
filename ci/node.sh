#!/usr/bin/env bash
set -euo pipefail
target=${1:?empty absolute test directory}
mkdir "$target/sdk"
cp sdk/typescript/{index.ts,package.json} "$target/sdk/"
cp contracts/{scenario.json,v0.2.1.json} ci/scenario.mjs "$target/"
cd "$target/sdk"
npm run build
npm pack --silent --ignore-scripts
cd ..
npm install --offline --no-audit --no-fund --ignore-scripts ./sdk/*.tgz
