#!/usr/bin/env bash
# Scenario 3 of ADR-0022: a package with an install script does not run it.
# A local package with a postinstall that would write a marker is
# installed the way web/ installs (its .npmrc, --ignore-scripts); the
# marker must not appear. Offline: nothing is downloaded.
set -euo pipefail
here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/evil" "$tmp/app"
cat > "$tmp/evil/package.json" <<'JSON'
{"name": "evil", "version": "1.0.0", "scripts": {"postinstall": "node -e \"require('fs').writeFileSync(process.env.MARKER, 'ran')\""}}
JSON
cat > "$tmp/app/package.json" <<'JSON'
{"name": "app", "private": true, "dependencies": {"evil": "file:../evil"}}
JSON
cp "$here/.npmrc" "$tmp/app/.npmrc"
export MARKER="$tmp/marker"
(cd "$tmp/app" && npm install --ignore-scripts --offline --no-audit --no-fund >/dev/null 2>&1)
if [ -e "$MARKER" ]; then
  echo "an install script ran: scripts must stay off" >&2
  exit 1
fi
# The same with the plain command: web/.npmrc alone keeps scripts off.
rm -rf "$tmp/app/node_modules" "$tmp/app/package-lock.json"
(cd "$tmp/app" && npm install --offline --no-audit --no-fund >/dev/null 2>&1)
if [ -e "$MARKER" ]; then
  echo "an install script ran without --ignore-scripts: web/.npmrc must turn them off" >&2
  exit 1
fi
# Control: with scripts allowed the marker does appear, so the two checks
# above are not passing for another reason.
rm -rf "$tmp/app/node_modules" "$tmp/app/package-lock.json" "$tmp/app/.npmrc"
(cd "$tmp/app" && npm install --ignore-scripts=false --offline --no-audit --no-fund >/dev/null 2>&1)
if [ ! -e "$MARKER" ]; then
  echo "control failed: the install script did not run even when allowed" >&2
  exit 1
fi
echo "install scripts stay off"
