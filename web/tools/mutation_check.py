#!/usr/bin/env python3
"""Weaken the UI's protections in a disposable copy of web/; each weakened
copy must fail its check (ADR-0022: every dependency check is confirmed by a
mutation; the CSRF handling of the UI too). Run: python3 web/tools/mutation_check.py
Needs web/node_modules (npm ci) for the vitest cases."""
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

WEB = Path(__file__).resolve().parent.parent
DEPS, SCRIPTS, VITEST = "deps", "scripts", "vitest"
CHECKS = {
    DEPS: ["python3", "-m", "unittest", "discover", "-s", "tools", "-p", "test_*.py"],
    SCRIPTS: ["bash", "tools/scripts_off.sh"],
    VITEST: ["npx", "vitest", "run"],
}
C = "tools/check_deps.py"

# (name, file, anchor, replacement, check)
CASES = [
    # Scenario 1: only approved direct dependencies, with exact versions.
    ("an unapproved package is refused", C, "if name not in approved_names:", "if False:", DEPS),
    ("exact versions only", C, "if not EXACT.match(version):", "if False:", DEPS),
    # Scenario 4: an approved name cites an accepted ADR that names it.
    ("the ADR must exist", C, "if len(docs) != 1:", "if len(docs) > 1:", DEPS),
    ("the ADR must be accepted", C, 'if not status or status.group(1) != "accepted":', "if not status:", DEPS),
    ("the ADR must name the package", C, 'if f"`{name}`" not in text:', "if False:", DEPS),
    # Scenario 2: the lockfile matches package.json and the registry table.
    ("the lockfile matches package.json", C, "if locked != direct_names:", "if False:", DEPS),
    ("direct packages are locked", C, "if (name, version) not in lock_rows:", "if False:", DEPS),
    ("every locked package has a row", C, "if key not in old:", "if False:", DEPS),
    ("no row without a locked package", C, "if key not in lock_rows:", "if False:", DEPS),
    ("licences match", C, "if old[key][0] != lock_rows[key][0]:", "if False:", DEPS),
    ("packages come from the registry", C, 'if not resolved.startswith(REGISTRY) or not integrity.startswith("sha512-"):',
     'if not integrity.startswith("sha512-"):', DEPS),
    ("packages carry an integrity hash", C, 'if not resolved.startswith(REGISTRY) or not integrity.startswith("sha512-"):',
     "if not resolved.startswith(REGISTRY):", DEPS),
    # Scenario 3: install scripts stay off.
    (".npmrc must turn scripts off (static)", C, 'if "ignore-scripts=true" not in [line.strip() for line in npmrc]:',
     "if False:", DEPS),
    (".npmrc turns scripts off (real install)", ".npmrc", "ignore-scripts=true", "ignore-scripts=false", SCRIPTS),
    # The UI's session handling (ADR-0023 п. 15).
    ("reads carry no CSRF token", "src/api.ts", 'if (method !== "GET" && method !== "HEAD" && csrf !== null) {',
     "if (csrf !== null) {", VITEST),
    ("changes carry the CSRF token", "src/api.ts", '    headers["X-Mimas-CSRF"] = csrf;\n', "", VITEST),
    ("a new session's CSRF token is used", "src/api.ts", "  if (reply.csrf_token) {\n    setCsrf", "  if (false) {\n    setCsrf",
     VITEST),
    ("a reloaded page signs in again", "src/App.tsx", 'notice: hasCsrf() ? null : "reloaded"', "notice: null", VITEST),
    ("the browser login asks for a cookie session", "src/api.ts", "{ username, password, web: true }",
     "{ username, password }", VITEST),
    ("the panel's text is shown in the chosen language", "src/ui.tsx", "lines.push(error.text[lang]);",
     'lines.push(error.text.ru);', VITEST),
    ("the wait of a 429 is shown", "src/ui.tsx", "if (error.retryAfter) {", "if (false) {", VITEST),
    ("a recovery code is sent as one", "src/screens.tsx", "{ recovery_code: code.trim() }", "{ code: code.trim() }", VITEST),
]


def main() -> int:
    caught, failed = 0, []
    for name, rel, anchor, replacement, check in CASES:
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp) / "web"
            shutil.copytree(WEB, copy, ignore=shutil.ignore_patterns("node_modules", "__pycache__"), symlinks=True)
            if (WEB / "node_modules").exists():
                (copy / "node_modules").symlink_to(WEB / "node_modules")
            target = copy / rel
            text = target.read_text(encoding="utf-8")
            if text.count(anchor) != 1:
                failed.append(f"{name}: anchor found {text.count(anchor)} times")
                continue
            target.write_text(text.replace(anchor, replacement, 1), encoding="utf-8")
            result = subprocess.run(CHECKS[check], cwd=copy, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if result.returncode == 0:
                failed.append(f"{name}: SURVIVED")
                print(f"SURVIVED {name}")
            else:
                caught += 1
                print(f"CAUGHT {name}")
    print(f"{caught}/{len(CASES)} UI mutations caught")
    for f in failed:
        print(f, file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
