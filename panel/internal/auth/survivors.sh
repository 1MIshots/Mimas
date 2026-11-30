#!/usr/bin/env bash
# Documents the setup-transaction re-check that no test can catch alone
# (panel/AUTH-REPORT.md): the mutant must still PASS the setup tests, because
# the single panel_setup row already makes a second use of a token useless.
# The expiry re-check is caught by a test since 2026-11-29 and is in
# mutation_check.py instead.
# Run from the repository root with MIMAS_TEST_DATABASE_URL set.
set -euo pipefail
root=$(pwd)
tests='^(TestSetup.*|TestParallelSetup.*|TestWrongSetupToken.*)$'
for mutation in 's/AND used_at IS NULL AND expires_at > clock_timestamp() RETURNING id/AND expires_at > clock_timestamp() RETURNING id/'; do
	work=$(mktemp -d)
	cp "$root/go.mod" "$root/go.sum" "$work/"
	cp -r "$root/panel" "$work/panel"
	before=$(md5sum "$work/panel/internal/auth/service.go")
	sed -i "$mutation" "$work/panel/internal/auth/service.go"
	if [ "$before" = "$(md5sum "$work/panel/internal/auth/service.go")" ]; then
		echo "anchor not found: $mutation" >&2
		exit 1
	fi
	if (cd "$work" && go test -count=1 -run "$tests" ./panel/internal/auth >/dev/null); then
		echo "SURVIVES as documented: $mutation"
	else
		echo "now CAUGHT (update AUTH-REPORT.md and mutation_check.py): $mutation"
	fi
	rm -rf "$work"
done
