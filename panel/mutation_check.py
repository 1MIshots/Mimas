"""Weaken Mimas Panel guards only in disposable copies; each must fail its tests.

Run from the repository root: python3 panel/mutation_check.py
Set MIMAS_TEST_DATABASE_URL for the database cases (CI does); without it they
are reported as skipped, never as caught.
"""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
GO = os.environ.get("GO_BIN", "go")
CFG, HTTP, DB, SRV = ("panel/internal/config", "panel/internal/httpapi", "panel/internal/db", "panel/internal/server")
CASES = [
    ("TTL is required without a default", CFG, "config.go", 'if s.AuthorizationLeaseTTL == "" {', "if false {",
     "TestAuthorizationLeaseTTLIsRequiredAndBounded"),
    ("TTL bounds", CFG, "config.go", "ttl < MinAuthorizationLeaseTTL || ttl > MaxAuthorizationLeaseTTL", "false",
     "TestAuthorizationLeaseTTLIsRequiredAndBounded"),
    ("unknown settings refused", CFG, "config.go", "decoder.DisallowUnknownFields()", "_ = decoder",
     "TestUnknownFieldsAndTrailingDataAreRefused"),
    ("trailing settings refused", CFG, "config.go", "if err := decoder.Decode(&trailing); err != io.EOF {", "if err := decoder.Decode(&trailing); err != io.EOF && false {",
     "TestUnknownFieldsAndTrailingDataAreRefused"),
    ("closing delimiters refused", CFG, "config.go", "var trailing any\n\tif err := decoder.Decode(&trailing); err != io.EOF {", "if _ = io.EOF; decoder.More() {",
     "TestLoadRequiresEOFWithOnlyTrailingWhitespace"),
    ("listen host required", CFG, "config.go", 'if err != nil || host == "" {', 'if err != nil || (host == "" && false) {',
     "TestListenMustBeAnExplicitHostAndPort"),
    ("listen port range", CFG, "config.go", "number < 1 || number > 65535", "number < 0",
     "TestListenMustBeAnExplicitHostAndPort"),
    ("database URL file private", CFG, "config.go", "info.Mode().Perm()&0o077 != 0", "false",
     "TestDatabaseURLFileMustExistBeNonEmptyAndPrivate"),
    ("database URL file non-empty", CFG, "config.go", 'if value == "" || strings.ContainsAny(value, "\\r\\n") {',
     'if strings.ContainsAny(value, "\\r\\n") {', "TestDatabaseURLFileMustExistBeNonEmptyAndPrivate"),
    ("config redacts the database URL", CFG, "config.go", "func (c Config) String() string {",
     "func (c Config) unusedString() string {", "TestTheDatabaseURLNeverAppearsInFormattedConfigOrErrors"),
    ("%#v redacts the database URL", CFG, "config.go", "func (c Config) GoString() string {",
     "func (c Config) unusedGoString() string {", "TestTheDatabaseURLNeverAppearsInFormattedConfigOrErrors"),
    ("readiness follows the database", HTTP, "health.go", "if err := db.Ping(ctx); err != nil {",
     "if err := db.Ping(ctx); err != nil && false {", "TestReadinessFollowsTheDatabase"),
    ("readiness is bounded", HTTP, "health.go", "ctx, cancel := context.WithTimeout(r.Context(), timeout)",
     "ctx, cancel := context.WithCancel(r.Context()); _ = timeout", "TestReadinessCheckIsBoundedByItsTimeout"),
    ("only GET and HEAD", HTTP, "health.go", "if r.Method == http.MethodGet || r.Method == http.MethodHead {",
     "if true {", "TestOnlyGetAndHeadAndKnownPaths"),
    ("server header timeout", SRV, "server.go", "ReadHeaderTimeout: 5 * time.Second,", "", "TestServerTimeoutsAreSet"),
    ("shutdown timeout reported", SRV, "server.go", "if err := srv.Shutdown(shutdownCtx); err != nil {",
     "if err := srv.Shutdown(shutdownCtx); err != nil && false {", "TestRunReportsShutdownTimeout"),
    ("database errors hide connection details", DB, "db.go",
     'return nil, errors.New("database is unreachable or refused the connection")', "return nil, err",
     "TestOpenRefusesAnUnreachableDatabaseWithoutLeakingTheURL"),
    ("PostgreSQL 18 required", DB, "db.go", "if number < MinServerVersion {", "if false {",
     "TestServerVersionBelowMinimumIsRefused"),
]


def run(directory, package, pattern):
    return subprocess.run([GO, "test", "./" + package, "-run", "^(" + pattern + ")$", "-count=1"],
                          cwd=directory, text=True, capture_output=True, timeout=300)


def main():
    caught = 0
    for name, package, filename, original, replacement, pattern in CASES:
        with tempfile.TemporaryDirectory(prefix="mimas-panel-mutation-") as directory:
            target = Path(directory)
            for item in ("go.mod", "go.sum"):
                shutil.copyfile(ROOT / item, target / item)
            shutil.copytree(ROOT / "panel", target / "panel", ignore=shutil.ignore_patterns("*.py", "__pycache__"))
            baseline = run(target, package, pattern)
            if baseline.returncode:
                raise SystemExit("baseline failed for " + name + "\n" + baseline.stdout + baseline.stderr)
            path = target / package / filename
            source = path.read_text(encoding="utf-8")
            if source.count(original) != 1:
                raise SystemExit("nonunique mutation anchor: " + name)
            path.write_text(source.replace(original, replacement), encoding="utf-8", newline="\n")
            mutated = run(target, package, pattern)
            output = mutated.stdout + mutated.stderr
            if "[build failed]" in output or "setup failed" in output or mutated.returncode == 0 or "--- FAIL" not in output:
                raise SystemExit("SURVIVED or invalid: " + name + "\n" + output)
            caught += 1
            print("CAUGHT " + name, flush=True)
    print(f"{caught}/{len(CASES)} panel mutations caught")


if __name__ == "__main__":
    main()
