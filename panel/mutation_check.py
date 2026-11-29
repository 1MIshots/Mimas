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
SCHEMA, E2E = "panel/internal/schema", "panel/e2e"
MIGRATION = "../../migrations/00001_identity.sql"  # relative to the schema package
MAIN = "../cmd/mimas-panel/main.go"  # relative to the e2e package
# These packages need PostgreSQL; without MIMAS_TEST_DATABASE_URL their cases are skipped, not caught.
NEEDS_DATABASE = {SCHEMA, E2E}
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
    ("subscription right belongs to the same user", SCHEMA, MIGRATION,
     "FOREIGN KEY (entitlement_id, user_id)\n        REFERENCES mimas.entitlements (id, user_id)",
     "FOREIGN KEY (entitlement_id)\n        REFERENCES mimas.entitlements (id)", "TestSubscriptionCannotUseAnotherUsersEntitlement"),
    ("external right needs its external identity", SCHEMA, MIGRATION,
     "(source = 'external' AND integration IS NOT NULL AND external_id IS NOT NULL)", "(source = 'external')",
     "TestEntitlementSourceIdentityAndVersionRules"),
    ("right version is positive", SCHEMA, MIGRATION, "CHECK (version > 0)", "CHECK (version >= 0)",
     "TestEntitlementSourceIdentityAndVersionRules"),
    ("quota is non-negative", SCHEMA, MIGRATION, "quota_bytes >= 0)", "quota_bytes >= -1)",
     "TestEntitlementSourceIdentityAndVersionRules"),
    ("external id unique per integration", SCHEMA, MIGRATION,
     "    CONSTRAINT entitlements_external_unique UNIQUE (integration, external_id),\n", "",
     "TestEntitlementSourceIdentityAndVersionRules"),
    ("user handle format", SCHEMA, MIGRATION, "'^[a-z0-9][a-z0-9._-]{0,63}$'", "'^.*$'", "TestUserHandlesAreUniqueAndNormalized"),
    ("user handle unique", SCHEMA, MIGRATION, "CONSTRAINT users_handle_unique UNIQUE (handle)",
     "CONSTRAINT users_handle_unique CHECK (true)", "TestUserHandlesAreUniqueAndNormalized"),
    ("subscribed right cannot be deleted", SCHEMA, MIGRATION,
     "REFERENCES mimas.entitlements (id, user_id) ON DELETE RESTRICT,", "REFERENCES mimas.entitlements (id, user_id) ON DELETE CASCADE,",
     "TestReferencesMustExistAndHistoryIsNotDeletedImplicitly"),
    ("user with a right cannot be deleted", SCHEMA, MIGRATION,
     "user_id     uuid        NOT NULL REFERENCES mimas.users (id) ON DELETE RESTRICT,",
     "user_id     uuid        NOT NULL REFERENCES mimas.users (id) ON DELETE CASCADE,",
     "TestReferencesMustExistAndHistoryIsNotDeletedImplicitly"),
    ("subscription revocation is consistent", SCHEMA, MIGRATION, "CHECK ((state = 'revoked') = (revoked_at IS NOT NULL))",
     "CHECK (true)", "TestSubscriptionRevocationIsConsistentAndKeepsTheRow"),
    ("concurrent migrations are serialized", SCHEMA, "schema.go", "goose.WithSessionLocker(locker))",
     "goose.WithVerbose(locker == nil))", "TestConcurrentMigrationsAreSerialized"),
    ("schema must match exactly, not only be new enough", SCHEMA, "schema.go", "if current != expected {",
     "if current < expected {", "TestCheckVersionRefusesANewerSchema"),
    ("unmigrated schema refused", SCHEMA, "schema.go", 'if errors.As(err, &pgErr) && pgErr.Code == "42P01" { // undefined_table',
     'if errors.As(err, &pgErr) && pgErr.Code == "42P01" && false {', "TestCheckVersionRefusesAnUnmigratedOrOlderSchema"),
    ("serve refuses a mismatched schema", E2E, MAIN, "if err := schema.CheckVersion(checkCtx, pool); err != nil {",
     "if err := schema.CheckVersion(checkCtx, pool); err != nil && false {", "TestDeployOnEmptyDatabaseAndKeepDataAcrossRestarts"),
]


def run(directory, package, pattern):
    return subprocess.run([GO, "test", "./" + package, "-run", "^(" + pattern + ")$", "-count=1"],
                          cwd=directory, text=True, capture_output=True, timeout=300)


def main():
    caught = skipped = 0
    has_database = bool(os.environ.get("MIMAS_TEST_DATABASE_URL"))
    for name, package, filename, original, replacement, pattern in CASES:
        if package in NEEDS_DATABASE and not has_database:
            skipped += 1
            print("SKIPPED (no database) " + name, flush=True)
            continue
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
    print(f"{caught}/{len(CASES)} panel mutations caught" + (f", {skipped} skipped without a database" if skipped else ""))
    if os.environ.get("MIMAS_TEST_DATABASE_REQUIRED") == "1" and skipped:
        raise SystemExit("database mutations were skipped although a database is required")


if __name__ == "__main__":
    main()
