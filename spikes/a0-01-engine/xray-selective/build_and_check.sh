#!/usr/bin/env bash
# Build/test only an isolated experimental Xray checkout. Never install it.
set -euo pipefail
umask 077

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd -- "$SCRIPT_DIR/../../.." && pwd)
: "${MIMAS_XRAY_SOURCE:?set an isolated pristine Xray checkout}"
: "${MIMAS_XRAY_ARTIFACTS:?set a private output directory}"
GO_BIN=${GO_BIN:-go}
python3 "$SCRIPT_DIR/prepare.py" --source "$MIMAS_XRAY_SOURCE" --check-pristine
[[ ! -e "$MIMAS_XRAY_SOURCE/common/session/mimas_revocation.go" ]] || { echo 'stock baseline requires pristine source' >&2; exit 1; }
[[ $("$GO_BIN" version) == 'go version go1.27.4 linux/amd64' ]] || { echo 'use pinned Go 1.27.4 linux/amd64' >&2; exit 1; }
mkdir -p "$MIMAS_XRAY_ARTIFACTS"
MIMAS_XRAY_SOURCE=$(cd -- "$MIMAS_XRAY_SOURCE" && pwd)
MIMAS_XRAY_ARTIFACTS=$(cd -- "$MIMAS_XRAY_ARTIFACTS" && pwd)
export GOTOOLCHAIN=local GOMAXPROCS=2
cd -- "$MIMAS_XRAY_SOURCE"
CGO_ENABLED=0 "$GO_BIN" build -p=2 -trimpath -o "$MIMAS_XRAY_ARTIFACTS/xray-stock" ./main
python3 "$SCRIPT_DIR/prepare.py" --source "$MIMAS_XRAY_SOURCE"
go_bin_directory=$(dirname -- "$(command -v "$GO_BIN")")
unformatted=$("$go_bin_directory/gofmt" -l proxy/proxy.go proxy/mimas_*test.go common/task/task.go common/task/periodic_test.go common/task/mimas_*.go common/session/mimas_revocation*.go common/mux/mimas_owner*.go \
  common/mux/session.go common/mux/server.go proxy/vless/inbound/mimas_users*.go proxy/vless/inbound/mimas_lease*.go \
  proxy/vless/inbound/inbound.go proxy/freedom/freedom.go app/proxyman/outbound/handler*.go \
  app/proxyman/outbound/mimas_*.go app/proxyman/outbound/outbound.go)
[[ -z "$unformatted" ]] || { printf 'Unformatted isolated source:\n%s\n' "$unformatted" >&2; exit 1; }
export CGO_ENABLED=1
"$GO_BIN" vet ./proxy ./common/task ./common/session ./common/mux ./proxy/vless/inbound ./proxy/freedom ./app/proxyman/outbound
"$GO_BIN" test -p=2 -trimpath -race -count=1 -timeout=60s ./proxy ./common/task ./common/session ./common/mux ./proxy/vless/inbound ./proxy/freedom ./app/proxyman/outbound
python3 "$SCRIPT_DIR/mutation_check.py" --source "$MIMAS_XRAY_SOURCE" --go "$GO_BIN"
python3 "$SCRIPT_DIR/overlay_mutation_check.py"
CGO_ENABLED=0 "$GO_BIN" build -p=2 -trimpath -o "$MIMAS_XRAY_ARTIFACTS/xray-selective" ./main
stock_digest=$(sha256sum "$MIMAS_XRAY_ARTIFACTS/xray-stock" | cut -d' ' -f1)
patched_digest=$(sha256sum "$MIMAS_XRAY_ARTIFACTS/xray-selective" | cut -d' ' -f1)
source_commit=$(git -C "$REPO_ROOT" rev-parse HEAD)
python3 "$REPO_ROOT/spikes/a0-01-engine/internal_probe.py" \
  --server "$MIMAS_XRAY_ARTIFACTS/xray-selective" --server-sha256 "$patched_digest" \
  --client "$MIMAS_XRAY_ARTIFACTS/xray-stock" --client-sha256 "$stock_digest" \
  --source-commit "$source_commit" --repeat 1 --flows 3 --udp-repeat 1 --detach \
  --out "$MIMAS_XRAY_ARTIFACTS/internal-result.json"
python3 "$REPO_ROOT/spikes/a0-01-engine/accounting_probe.py" \
  --server "$MIMAS_XRAY_ARTIFACTS/xray-selective" --server-sha256 "$patched_digest" \
  --client "$MIMAS_XRAY_ARTIFACTS/xray-stock" --client-sha256 "$stock_digest" \
  --source-commit "$source_commit" --repeat 1 --flows 3 \
  --out "$MIMAS_XRAY_ARTIFACTS/accounting-result.json"
python3 "$REPO_ROOT/spikes/a0-01-engine/accounting_probe.py" \
  --server "$MIMAS_XRAY_ARTIFACTS/xray-selective" --server-sha256 "$patched_digest" \
  --client "$MIMAS_XRAY_ARTIFACTS/xray-stock" --client-sha256 "$stock_digest" \
  --source-commit "$source_commit" --repeat 1 --flows 3 --origin-tls \
  --out "$MIMAS_XRAY_ARTIFACTS/accounting-tls-result.json"
printf '%s  xray-stock\n%s  xray-selective\n' "$stock_digest" "$patched_digest" >"$MIMAS_XRAY_ARTIFACTS/SHA256SUMS"
