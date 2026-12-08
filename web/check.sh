#!/usr/bin/env bash
# The UI's checks (ADR-0022 п. 8): the CI job `ui` runs this, and so does a
# developer before a PR. Needs Node (web/.node-version), Python 3 and Go.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
root="$(dirname "$here")"
cd "$here"

want="$(tr -d '[:space:]' < .node-version)"
have="$(node --version)"
if [ "$have" != "v$want" ]; then
  echo "node $have, but web/.node-version says $want" >&2
  exit 1
fi

echo "== dependencies (ADR-0022 п. 3, ADR-0031)"
python3 -m unittest discover -s tools -p 'test_*.py'
python3 tools/check_deps.py
# npm ci refuses a lockfile that does not match package.json (scenario 2).
npm ci --ignore-scripts --no-audit --no-fund

echo "== install scripts stay off (scenario 3)"
bash tools/scripts_off.sh

echo "== types, component tests, axe-core"
npm run -s typecheck
npm test --silent

echo "== mutations of the checks and of the UI's session handling"
python3 tools/mutation_check.py

echo "== build and embed"
npm run -s build
cd "$root"
go test -count=1 -tags webui ./panel/internal/webui/
out="$(mktemp -d)"
trap 'rm -rf "$out"' EXIT
go build -tags webui -o "$out/mimas-panel" ./panel/cmd/mimas-panel
echo "web/check.sh: all UI checks passed"
