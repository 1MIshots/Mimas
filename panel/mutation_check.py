"""Weaken Mimas Panel guards only in disposable copies; each must fail its tests.

Run from the repository root: python3 panel/mutation_check.py
Set MIMAS_TEST_DATABASE_URL for the database cases (CI does); without it they
are reported as skipped, never as caught.
"""

import os
import re
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
GO = os.environ.get("GO_BIN", "go")
CFG, HTTP, DB, SRV = ("panel/internal/config", "panel/internal/httpapi", "panel/internal/db", "panel/internal/server")
SCHEMA, E2E = "panel/internal/schema", "panel/e2e"
AUTH, API = "panel/internal/auth", "panel/internal/api"
ENT = "panel/internal/entitlements"
PKI, NODES, CONTROL = "panel/internal/pki", "panel/internal/nodes", "panel/internal/control"
CMD = "panel/internal/commands"
ACCESS, STATE = "panel/internal/access", "panel/internal/accessstate"
AGENT = "panel/internal/testagent"
USAGE = "panel/internal/usage"
MIGRATION4 = "../../migrations/00004_nodes.sql"  # relative to a package under panel/internal
MIGRATION3 = "../../migrations/00003_entitlement_api.sql"  # relative to a package under panel/internal
MIGRATION = "../../migrations/00001_identity.sql"  # relative to the schema package
MAIN = "../cmd/mimas-panel/main.go"  # relative to the e2e package
# These packages need PostgreSQL; without MIMAS_TEST_DATABASE_URL their cases are skipped, not caught.
NEEDS_DATABASE = {SCHEMA, E2E, AUTH, API, ENT, NODES, CONTROL, CMD, STATE, USAGE}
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
    ("shutdown not held by a connection without a request", SRV, "server.go", "\t\t\t\t_ = c.Close()", "\t\t\t\t_ = c",
     "TestRunIsNotHeldByAConnectionWithoutARequest"),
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
    # Step 3: administrator authentication (ADR-0017).
    ("only one first administrator", AUTH, "service.go",
     "_, err = tx.Exec(ctx, `INSERT INTO mimas.panel_setup (admin_id, setup_token_id) VALUES ($1, $2)`, admin.ID, tokenID)",
     "_, err = tokenID, error(nil)", "TestParallelSetupWithManyTokensCreatesOneAdministrator"),
    ("setup transaction re-checks the token expiry", AUTH, "service.go",
     "AND used_at IS NULL AND expires_at > clock_timestamp() RETURNING id", "AND used_at IS NULL RETURNING id",
     "TestSetupTokenExpiringBetweenPreCheckAndTransactionIsRefused"),
    ("wrong setup token costs no hash", AUTH, "service.go", "if !usable {", "if false {", "TestWrongSetupTokenCostsNoPasswordHash"),
    ("password stored only as a hash", AUTH, "service.go", "username, hash).Scan(&admin.ID)",
     'username, "pbkdf2-sha256$"+password+hash[:0]).Scan(&admin.ID)', "TestDatabaseHoldsNoPlaintextSecrets"),
    ("login locks after the limit", AUTH, "service.go", "if attempts > s.policy.MaxFailures {", "if false {",
     "TestLoginIsLockedAfterRepeatedFailuresEvenWithTheRightPassword|TestParallelGuessesAreCappedBeforeAnyPasswordIsHashed"),
    ("lock outlives the failure window", AUTH, "service.go",
     "t.locked_until <= now() OR (t.locked_until IS NULL AND t.window_started_at <= now() - $2::interval) THEN 1 ELSE",
     "t.locked_until <= now() OR t.window_started_at <= now() - $2::interval THEN 1 ELSE", "TestLockOutlivesTheFailureWindow"),
    ("old failures are forgotten", AUTH, "service.go",
     "THEN 1 ELSE t.failures + 1 END", "THEN t.failures + 1 ELSE t.failures + 1 END", "TestFailuresOutsideTheWindowAreForgotten"),
    ("unknown username is hashed too", AUTH, "service.go", "\t\tstored = s.dummy", "\t\treturn Session{}, ErrInvalidCredentials",
     "TestUnknownUsernamesAreThrottledLikeKnownOnes"),
    ("dummy password never logs in", AUTH, "service.go", "if !known || verr != nil || !ok {", "if verr != nil || !ok || known && false {",
     "TestTheDummyPasswordNeverLogsIn"),
    ("concurrent hashes bounded", AUTH, "service.go", "hashes: make(chan struct{}, policy.MaxConcurrentHashes)",
     "hashes: make(chan struct{}, 1000)", "TestPasswordHashingConcurrencyIsBounded"),
    ("logged-out session refused", AUTH, "service.go", "AND s.revoked_at IS NULL AND s.expires_at", "AND s.expires_at",
     "TestLogoutRevokesOnlyThatSession"),
    ("expired session refused", AUTH, "service.go", "s.expires_at > now() AND s.last_seen_at", "s.last_seen_at",
     "TestSessionExpiresAbsolutelyAndAfterIdleTime"),
    ("idle session refused", AUTH, "service.go", "AND s.last_seen_at > now() - $2::interval",
     "AND (s.last_seen_at > now() - $2::interval OR true)", "TestSessionExpiresAbsolutelyAndAfterIdleTime"),
    ("revoked API token refused", AUTH, "service.go", "AND t.revoked_at IS NULL AND t.expires_at > now()",
     "AND t.expires_at > now()", "TestAPITokenScopesExpiryAndRevocation"),
    ("expired API token refused", AUTH, "service.go", "AND t.revoked_at IS NULL AND t.expires_at > now()",
     "AND t.revoked_at IS NULL", "TestAPITokenScopesExpiryAndRevocation"),
    ("API token scopes enforced", AUTH, "service.go", "return p.Kind == KindAPI && slices.Contains(p.Scopes, scope)",
     "return p.Kind == KindAPI", "TestAPITokenScopesExpiryAndRevocation"),
    ("API token cannot mint tokens", AUTH, "service.go", "if p.Kind != KindSession {\n\t\treturn APIToken{}, ErrForbidden",
     "if false {\n\t\treturn APIToken{}, ErrForbidden", "TestOnlyAnAdministratorSessionManagesAPITokens"),
    ("API token cannot revoke tokens", AUTH, "service.go", "if p.Kind != KindSession {\n\t\treturn ErrForbidden\n\t}\n\tif !uuidPattern",
     "if false {\n\t\treturn ErrForbidden\n\t}\n\tif !uuidPattern", "TestOnlyAnAdministratorSessionManagesAPITokens"),
    ("OWASP iteration count", AUTH, "password.go", "DefaultIterations = 600_000", "DefaultIterations = 100_000",
     "TestProductionIterationsFollowOWASP"),
    ("minimum password length", AUTH, "password.go", "utf8.RuneCountInString(password) < minPasswordRunes",
     "utf8.RuneCountInString(password) < 1", "TestPasswordLengthPolicy"),
    ("random salt", AUTH, "password.go", "if _, err := rand.Read(salt); err != nil {", "if _, err := rand.Read(salt[:0]); err != nil {",
     "TestPasswordHashIsSaltedAndRecordsItsParameters"),
    ("password comparison", AUTH, "password.go", "return subtle.ConstantTimeCompare(got, want) == 1, nil", "return subtle.ConstantTimeCompare(got, got) == 1, nil",
     "TestPasswordHashVerifiesOnlyTheSamePassword"),
    ("one Authorization header", API, "api.go", "if len(values) != 1 {", "if len(values) == 0 {",
     "TestEveryInvalidCredentialGetsTheSame401"),
    ("WWW-Authenticate on 401", API, "api.go", '\t\tw.Header().Set("WWW-Authenticate", "Bearer")\n', "",
     "TestEveryInvalidCredentialGetsTheSame401"),
    ("endpoint scope check", API, "api.go", "if !principal(r).Allows(scope) {", "if false {", "TestScopesAreEnforcedPerEndpoint"),
    ("access log without the query", API, "api.go", '"path", r.URL.Path,', '"path", r.URL.String(),',
     "TestAccessLogNeverRecordsHeadersQueryOrBody"),
    ("request body bounded", API, "api.go", "r.Body = http.MaxBytesReader(w, r.Body, maxBodyBytes)", "_ = maxBodyBytes",
     "TestRequestBodiesAreStrictAndBounded"),
    ("unknown JSON fields refused", API, "api.go", "decoder.DisallowUnknownFields()", "_ = decoder",
     "TestRequestBodiesAreStrictAndBounded"),
    ("token replies not cached", API, "api.go",
     'w.Header().Set("Content-Type", "application/json")\n\tw.Header().Set("Cache-Control", "no-store")',
     'w.Header().Set("Content-Type", "application/json")', "TestAdministratorScenarioThroughTheAPI"),
    ("setup token file new and private", E2E, MAIN, "os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600", "os.O_WRONLY|os.O_CREATE|os.O_TRUNC, 0o644",
     "TestAdministratorScenarioWithTheRealBinary"),
    ("setup token never printed", E2E, MAIN, 'works once\\n", out, ttl)', 'works once\\n", out+" "+token, ttl)',
     "TestAdministratorScenarioWithTheRealBinary"),
    # Step 4: Entitlement API (ADR-0018, MIM-API-001).
    ("equal version is stale", ENT, "store.go", "if ev.Version <= current {", "if ev.Version < current {",
     "TestStaleEventNeverWidensAccess"),
    ("older version is stale", ENT, "store.go", "if ev.Version <= current {", "if false {",
     "TestStaleEventNeverWidensAccess"),
    ("repeated event is a replay", ENT, "store.go", "if tag.RowsAffected() == 0 {", "if tag.RowsAffected() < 0 {",
     "TestReplayReturnsTheStoredOutcomeAndTheCurrentRight"),
    ("reused event id with another request refused", ENT, "store.go", "if string(stored) != string(digest) {", "if false {",
     "TestSameEventIDWithADifferentRequestIsRefused"),
    ("replay keeps the stored outcome", ENT, "store.go", "Outcome: Outcome(*verdict), Replay: true}",
     "Outcome: OutcomeApplied, Replay: true}", "TestStaleEventNeverWidensAccess"),
    ("change numbers follow commit order", ENT, "store.go",
     "SELECT pg_advisory_xact_lock(hashtextextended('mimas.entitlement_changes:' || $1, 0))", "SELECT length($1::text)",
     "TestReconciliationLosesNoChangeWhenCommitsAreReordered"),
    ("a new right's number is renewed under the order lock", ENT, "store.go",
     "_, err = tx.Exec(ctx, `UPDATE mimas.entitlements SET change_seq = nextval('mimas.entitlement_change_seq') WHERE id = $1`, id)",
     "_ = id", "TestReconciliationLosesNoNewRightInsertedBeforeTheOrderLock"),
    ("stale outcome answered with 409", API, "entitlements.go",
     "reply(w, http.StatusConflict, body)\n\tcase entitlements.OutcomeUserMismatch:",
     "reply(w, http.StatusOK, body)\n\tcase entitlements.OutcomeUserMismatch:", "TestStaleReactivationOfARevokedRightIsRefused"),
    ("reply carries the stored outcome", API, "entitlements.go", '"outcome": string(result.Event.Outcome)', '"outcome": "applied"',
     "TestStaleReactivationOfARevokedRightIsRefused"),
    ("user of a right is fixed", ENT, "store.go", "if userID != currentUser {", "if false {",
     "TestTheUserOfARightCannotChange"),
    ("right row locked before comparing", ENT, "store.go", "AND external_id = $2 FOR UPDATE`", "AND external_id = $2`",
     "TestParallelShuffledDuplicatedDeliveryEndsAtTheHighestVersion|TestAnEventWaitingForTheRightIsComparedAfterTheLock"),
    ("parallel first events share one right", ENT, "store.go",
     "ON CONFLICT (integration, external_id) DO NOTHING RETURNING id", "RETURNING id",
     "TestParallelFirstEventsCreateOneRight"),
    ("read only own integration", ENT, "store.go", "WHERE e.integration = $1 AND e.external_id = $2",
     "WHERE e.external_id = $2 AND $1 <> ''", "TestIntegrationsAreIsolated"),
    ("cursor excludes the last seen change", ENT, "store.go", "AND e.change_seq > $2", "AND e.change_seq >= $2",
     "TestListReturnsChangesInOrderWithACursor"),
    ("a change moves the right after the cursor", ENT, "store.go",
     "updated_at = now(), change_seq = nextval('mimas.entitlement_change_seq')", "updated_at = now()",
     "TestListReturnsChangesInOrderWithACursor"),
    ("expired right is not effective", ENT, "store.go", "e.valid_until <= now() THEN 'expired'",
     "e.valid_until <= now() - interval '100 years' THEN 'expired'", "TestEffectiveStateFollowsTheValidityDate"),
    ("event state validated", ENT, "store.go", "case e.State != StateActive && e.State != StateSuspended && e.State != StateRevoked:",
     "case false:", "TestEventsAreValidated"),
    ("validity is part of the event identity", API, "../entitlements/store.go", 'e.State + "\\x00" + until + "\\x00" + quota',
     'e.State + "\\x00" + "\\x00" + quota + until[:0]', "TestStaleReactivationOfARevokedRightIsRefused"),
    ("replay marked in the reply", API, "entitlements.go", '\t\tw.Header().Set("Idempotent-Replay", "true")\n', "",
     "TestStaleReactivationOfARevokedRightIsRefused"),
    ("only an integration token writes rights", API, "entitlements.go",
     "if p := principal(r); p.Kind != auth.KindAPI || p.Integration == \"\" {", "if p := principal(r); false && p.Kind == \"\" {",
     "TestOnlyTheIntegrationTokenReachesItsRights"),
    ("rights token needs an integration", AUTH, "service.go", "if rights && req.Integration == \"\" {", "if false && rights {",
     "TestAPITokenRequestIsValidated"),
    ("token carries its integration", AUTH, "service.go", "coalesce(t.integration, '')", "coalesce(NULL::text, '')",
     "TestRightsTokenCarriesItsIntegration"),
    ("database requires an integration for rights tokens", AUTH, MIGRATION3,
     "CHECK (integration IS NOT NULL OR revoked_at IS NOT NULL", "CHECK (true OR integration IS NOT NULL OR revoked_at IS NOT NULL",
     "TestRightsTokenCarriesItsIntegration"),
    ("upgrade revokes rights tokens without integration", SCHEMA, MIGRATION3,
     "    WHERE integration IS NULL AND scopes &&", "    WHERE false AND integration IS NULL AND scopes &&",
     "TestUpgradeRevokesRightsTokensWithoutAnIntegration"),
    ("applied versions recorded in order", ENT, "../../migrations/00003_entitlement_api.sql",
     "CONSTRAINT entitlements_change_seq_unique UNIQUE (change_seq);", "CONSTRAINT entitlements_change_seq_unique CHECK (true);",
     "TestNothingCanShareAChangeSequence"),
    # Step 5a: nodes, panel CA, enrollment, mutual TLS (ADR-0019, MIM-NODE-001).
    ("CA key must be private", PKI, "pki.go", "info.Mode().Perm()&0o077 != 0", "false", "TestLoadRefusesAKeyOthersCanRead"),
    ("CA key must match the certificate", PKI, "pki.go", "!ok || !pub.Equal(&key.PublicKey)", "!ok || false && pub == nil",
     "TestLoadRefusesAKeyThatDoesNotMatchTheCertificate"),
    ("CA files never overwritten", PKI, "pki.go", "os.O_WRONLY|os.O_CREATE|os.O_EXCL, mode", "os.O_WRONLY|os.O_CREATE|os.O_TRUNC, mode",
     "TestCAFilesRoundTripAndTheKeyIsPrivate"),
    ("node identity set by the panel", PKI, "pki.go", "URIs:         []*url.URL{u},", "URIs:         append(csr.URIs, u)[:len(csr.URIs)],",
     "TestNodeCertificateIdentityComesFromThePanelNotTheCSR"),
    ("node certificate is client-only", PKI, "pki.go", "ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageClientAuth},",
     "ExtKeyUsage:  []x509.ExtKeyUsage{x509.ExtKeyUsageClientAuth, x509.ExtKeyUsageServerAuth},",
     "TestNodeCertificateIdentityComesFromThePanelNotTheCSR"),
    ("CSR signature checked", PKI, "pki.go", "if err := csr.CheckSignature(); err != nil {", "if err := csr.CheckSignature(); err != nil && false {",
     "TestSignNodeCSRRefusesBadInput"),
    ("exactly one node URI", PKI, "pki.go", "if c == nil || len(c.URIs) != 1 {", "if c == nil || len(c.URIs) == 0 {",
     "TestNodeIDFromCertNeedsExactlyOneNodeURI"),
    ("enrollment token single use", NODES, "store.go", "AND used_at IS NULL AND expires_at > clock_timestamp() RETURNING id",
     "AND expires_at > clock_timestamp() RETURNING id",
     "TestParallelEnrollmentWithOneTokenIssuesOneCertificate"),
    ("enrollment re-checks the expiry", NODES, "store.go", "AND used_at IS NULL AND expires_at > clock_timestamp() RETURNING id",
     "AND used_at IS NULL RETURNING id",
     "TestTokenExpiringWhileTheCSRIsSignedIsRefused"),
    ("enrollment token lifetime bounded", NODES, "store.go", "if ttl <= 0 || ttl > maxTokenTTL {", "if ttl <= 0 {",
     "TestEnrollmentTokenExpiresAndHasABoundedLifetime"),
    ("re-enrollment revokes the old certificate", NODES, "store.go", "WHERE node_id = $1 AND revoked_at IS NULL`, nodeID); err != nil {",
     "WHERE false AND node_id = $1 AND revoked_at IS NULL`, nodeID); err != nil {", "TestReEnrollmentRevokesThePreviousCertificate"),
    ("authorize by serial", NODES, "store.go", "WHERE node_id = $1 AND serial = $2 AND revoked_at IS NULL AND not_after > now())",
     "WHERE node_id = $1 AND $2 <> '' AND revoked_at IS NULL AND not_after > now())",
     "TestReEnrollmentRevokesThePreviousCertificate"),
    ("authorize refuses a revoked certificate", NODES, "store.go", "AND serial = $2 AND revoked_at IS NULL AND not_after > now())",
     "AND serial = $2 AND not_after > now())", "TestAuthorizeChecksRevocationExpiryAndTheNodeOnEveryCall"),
    ("authorize refuses an expired certificate", NODES, "store.go", "AND serial = $2 AND revoked_at IS NULL AND not_after > now())",
     "AND serial = $2 AND revoked_at IS NULL)", "TestAuthorizeChecksRevocationExpiryAndTheNodeOnEveryCall"),
    ("online only within the window", NODES, "store.go", "coalesce(n.last_seen_at > now() - $1::interval, false)",
     "coalesce(n.last_seen_at > now() - $1::interval - interval '1 hour', false)", "TestHeartbeatMarksTheNodeOnlineForThirtySeconds"),
    ("one current certificate per node in the database", NODES, MIGRATION4, "CREATE UNIQUE INDEX node_certificates_one_current",
     "CREATE INDEX node_certificates_one_current", "TestDatabaseAllowsOneCurrentCertificatePerNode"),
    ("control endpoint is TLS 1.3 only", CONTROL, "control.go", "MinVersion:   tls.VersionTLS13,", "MinVersion:   tls.VersionTLS12,",
     "TestOnlyTLS13IsAccepted"),
    ("client certificates verified by the CA", CONTROL, "control.go", "ClientAuth:   tls.VerifyClientCertIfGiven,", "ClientAuth:   tls.RequestClientCert,",
     "TestCertificateFromAnotherCAFailsTheHandshake"),
    ("current certificate checked on every request", CONTROL, "control.go",
     "nodeID, err := h.store.Authorize(r.Context(), r.TLS.VerifiedChains[0][0])", "nodeID, err := pki.NodeIDFromCert(r.TLS.VerifiedChains[0][0])",
     "TestEveryRequestNeedsTheCurrentCertificate"),
    ("message node id must match the certificate", CONTROL, "control.go", 'if claimed != "" && claimed != nodeID {', "if false {",
     "TestANodeCannotSpeakForAnother"),
    ("hello picks only a supported version", CONTROL, "control.go", "if slices.Contains(supported, v) && v > chosen {", "if v > chosen {",
     "TestProtocolVersionIsNegotiated"),
    ("heartbeat refuses an unsupported version", CONTROL, "control.go", "if !slices.Contains(supported, in.ProtocolVersion) {", "if false {",
     "TestProtocolVersionIsNegotiated"),
    ("only a session manages nodes", API, "nodes.go", "if principal(r).Kind != auth.KindSession {", "if false {",
     "TestAPITokensCannotManageNodes"),
    ("control settings complete", CFG, "config.go", 'if c.CAKeyFile == "" || c.CACertFile == "" {', "if false {",
     "TestControlSettingsAreOptionalButComplete"),
    # Codex review of PR #24: token expiry after a lock wait, HTTP/2 on the real serve path.
    ("enrollment expiry uses the real clock", NODES, "store.go", "AND used_at IS NULL AND expires_at > clock_timestamp() RETURNING id",
     "AND used_at IS NULL AND expires_at > now() RETURNING id", "TestEnrollmentRefusesATokenThatExpiredDuringALockWait"),
    ("enrollment locks the token before checking it", NODES, "store.go",
     "WHERE token_hash = $1 AND node_id = $2 FOR UPDATE`", "WHERE token_hash = $1 AND node_id = $2`",
     "TestEnrollmentRefusesATokenThatExpiredDuringALockWait"),
    ("setup expiry uses the real clock", AUTH, "service.go", "AND used_at IS NULL AND expires_at > clock_timestamp() RETURNING id",
     "AND used_at IS NULL AND expires_at > now() RETURNING id", "TestSetupRefusesATokenThatExpiredDuringALockWait"),
    ("setup locks the token before checking it", AUTH, "service.go", "SELECT id FROM mimas.setup_tokens WHERE token_hash = $1 FOR UPDATE`",
     "SELECT id FROM mimas.setup_tokens WHERE token_hash = $1`", "TestSetupRefusesATokenThatExpiredDuringALockWait"),
    ("control endpoint offers HTTP/2", CONTROL, "control.go", 'NextProtos:   []string{"h2", "http/1.1"},', 'NextProtos:   []string{"http/1.1"},',
     "TestControlEndpointNegotiatesHTTP2OnTheRealServePath"),
    # Step 5b: persistent command queue (ADR-0007, MIM-NODE-002/004).
    ("numbering locks the node", CMD, "store.go", "SELECT command_kinds FROM mimas.nodes WHERE id = $1 FOR UPDATE`",
     "SELECT command_kinds FROM mimas.nodes WHERE id = $1`", "TestEnqueueNumbersCommandsPerNodeWithoutGaps"),
    ("numbers have no gaps", CMD, "store.go", "coalesce(max(seq), 0) + 1", "coalesce(max(seq), 0) + 2",
     "TestEnqueueNumbersCommandsPerNodeWithoutGaps"),
    ("only declared kinds are queued", CMD, "store.go", "if !slices.Contains(kinds, kind) {", "if false {",
     "TestEnqueueRefusesWhatTheNodeDidNotDeclareWithoutTakingANumber"),
    ("payload must be an object", CMD, "store.go", "compact.Bytes()[0] != '{'", "compact.Bytes()[0] == 0",
     "TestEnqueueRefusesWhatTheNodeDidNotDeclareWithoutTakingANumber"),
    ("delivery window bounded", CMD, "store.go", "ORDER BY seq LIMIT $2 FOR UPDATE`, nodeID, Window)", "ORDER BY seq LIMIT $2 + 5 FOR UPDATE`, nodeID, Window)",
     "TestPollDeliversInOrderWithinAWindowAndRedeliversTheSameBytes"),
    ("delivery in sequence order", CMD, "store.go", "ORDER BY seq LIMIT $2 FOR UPDATE`", "ORDER BY seq DESC LIMIT $2 FOR UPDATE`",
     "TestPollDeliversInOrderWithinAWindowAndRedeliversTheSameBytes"),
    ("finished commands never redelivered", CMD, "store.go", "WHERE node_id = $1 AND finished_at IS NULL\n\t\t\tORDER BY seq",
     "WHERE node_id = $1\n\t\t\tORDER BY seq", "TestOnlyAFinalAcknowledgementFinishesACommandAndOnlyOnce"),
    ("undeclared pending command blocks delivery", CMD, "store.go", "if !slices.Contains(kinds, c.Kind) {", "if false {",
     "TestAnUnsupportedPendingCommandBlocksTheQueueVisibly"),
    ("nothing is sent past a blocked command", CMD, "store.go", "\t\t\t\tbreak\n\t\t\t}\n\t\t\td.Open = append(d.Open, c.ID)\n",
     "\t\t\t\tcontinue\n\t\t\t}\n\t\t\td.Open = append(d.Open, c.ID)\n", "TestAnUnsupportedPendingCommandBlocksTheQueueVisibly"),
    ("acknowledgement states closed", CMD, "store.go",
     "if ack.State != StateApplied && ack.State != StateFailed && ack.State != StateNeedsCheck {", "if false {",
     "TestOnlyAFinalAcknowledgementFinishesACommandAndOnlyOnce"),
    ("only the owner acknowledges", CMD, "store.go", "case owner != nodeID:", "case owner == \"\":",
     "TestANodeCannotAcknowledgeOrReceiveAnotherNodesCommands"),
    ("acknowledgement names the right seq", CMD, "store.go", "case seq != ack.Seq:", "case seq < 0:",
     "TestOnlyAFinalAcknowledgementFinishesACommandAndOnlyOnce"),
    ("undelivered command cannot be acknowledged", CMD, "store.go", "case state == StateQueued:", "case false:",
     "TestOnlyAFinalAcknowledgementFinishesACommandAndOnlyOnce"),
    ("a finished command keeps its result", CMD, "store.go", "case state != StateDelivered:", "case false:",
     "TestOnlyAFinalAcknowledgementFinishesACommandAndOnlyOnce"),
    ("acknowledgements bounded in size", CMD, "store.go", "if len([]rune(ack.Reason)) > maxReasonChars {", "if false {",
     "TestOnlyAFinalAcknowledgementFinishesACommandAndOnlyOnce"),
    ("hello replaces the declared kinds", CONTROL, "control.go", "if err := h.cmds.SetKindsAs(r.Context(), h.guard(r), nodeID, in.CommandKinds); err != nil {",
     "if err := error(nil); err != nil {", "TestHelloWithoutAKindBlocksItsCommandsVisibly"),
    # Codex review of PR #25: payload bytes on the wire, Poll/ACK race.
    ("control replies keep the payload bytes", CONTROL, "control.go", "encoder.SetEscapeHTML(false)", "encoder.SetEscapeHTML(true)",
     "TestWirePayloadMatchesItsChecksum"),
    ("API replies keep the payload bytes", API, "api.go", "encoder.SetEscapeHTML(false)", "encoder.SetEscapeHTML(true)",
     "TestCommandReplyCarriesThePayloadBytesOfItsChecksum"),
    ("payload stored in the encoder's form", CMD, "store.go", "return bytes.TrimSuffix(out.Bytes(), []byte{'\\n'}), nil",
     "return compact.Bytes(), nil", "TestCanonicalPayloadSurvivesEncodingUnchanged"),
    ("payload must be valid UTF-8", CMD, "store.go", "if !utf8.Valid(compact.Bytes()) {", "if !utf8.Valid(compact.Bytes()) && false {",
     "TestCanonicalPayloadRefusesInvalidUTF8"),
    ("poll locks the rows it delivers", CMD, "store.go", "ORDER BY seq LIMIT $2 FOR UPDATE`", "ORDER BY seq LIMIT $2`",
     "TestPollDoesNotFailWhenAnAckCommitsDuringDelivery"),
    # Step 5c: HTTP/2 NDJSON stream over the same queue (ADR-0007).
    ("stream needs HTTP/2", CONTROL, "stream.go", "if r.ProtoMajor != 2 {", "if false {", "TestStreamNeedsHTTP2"),
    ("stream lifts the server read timeout", CONTROL, "stream.go", "_ = rc.SetReadDeadline(time.Time{})", "_ = rc",
     "TestStreamOutlivesTheServerReadAndWriteTimeouts"),
    ("each stream write has its own deadline", CONTROL, "stream.go", "_ = rc.SetWriteDeadline(time.Now().Add(h.timing.StreamWrite))",
     "_ = h.timing.StreamWrite", "TestAClientThatStopsReadingIsCutOff"),
    ("stream re-checks the certificate", CONTROL, "stream.go", "d, err := h.cmds.Deliver(ctx, guard, nodeID, sent)",
     "d, err := h.cmds.Deliver(ctx, nil, nodeID, sent)", "TestRevocationClosesAnOpenStream"),
    ("silent node disconnected", CONTROL, "stream.go", "if time.Since(lastHeard) > h.timing.StreamSilence {", "if time.Since(lastHeard) > h.timing.StreamSilence && false {",
     "TestASilentNodeIsDisconnected"),
    ("a message resets the silence timer", CONTROL, "stream.go", "\t\t\tlastHeard = time.Now()\n\t\t\tswitch m.Type {",
     "\t\t\t_ = lastHeard\n\t\t\tswitch m.Type {", "TestStreamOutlivesTheServerReadAndWriteTimeouts"),
    ("stream sends a command once", CONTROL, "stream.go", "sent = append(sent, c.ID)", "sent = append(sent[:0:0], sent...)",
     "TestStreamDeliversCommandsAndAcceptsAcknowledgements"),
    ("stream line size bounded", CONTROL, "stream.go", "bufio.NewReaderSize(r.Body, maxStreamLine)", "bufio.NewReaderSize(r.Body, 1<<20)",
     "TestStreamRefusesBadAndOversizedLines"),
    ("stream refuses unknown fields", CONTROL, "stream.go", "decoder.DisallowUnknownFields()", "_ = decoder",
     "TestStreamRefusesBadAndOversizedLines"),
    ("stream heartbeat needs a nonce", CONTROL, "stream.go", 'if m.Nonce == "" || len(m.Nonce) > maxNonce ||', "if len(m.Nonce) > maxNonce ||",
     "TestStreamRefusesBadAndOversizedLines"),
    ("stream keeps the payload bytes", CONTROL, "stream.go", "encoder.SetEscapeHTML(false)", "encoder.SetEscapeHTML(true)",
     "TestStreamPayloadMatchesItsChecksum"),
    ("access log keeps the writer reachable", API, "api.go", "func (s *statusRecorder) Unwrap() http.ResponseWriter",
     "func (s *statusRecorder) unwrapHidden() http.ResponseWriter", "TestAccessLogKeepsFlushAndDeadlinesReachable"),
    ("stream skips what it already sent", CMD, "store.go", "if !slices.Contains(except, c.ID) {", "if true || !slices.Contains(except, c.ID) {",
     "TestPollExceptSkipsCommandsAlreadySentOnTheStream"),
    # Codex review of PR #26: the certificate is re-checked inside the
    # transaction of every change made for a node; a write deadline is lifted
    # after a successful write; the stream keeps only open commands as sent.
    ("guard locks the certificate row", NODES, "store.go", "revoked_at IS NULL FOR SHARE`,",
     "revoked_at IS NULL`,", "TestGuardWaitsForARevocationInProgress"),
    ("guard judges expiry after the wait", NODES, "store.go", "SELECT $1::timestamptz > clock_timestamp()",
     "SELECT $1::timestamptz > now()", "TestGuardJudgesExpiryAfterTheLockWait|TestReviewGuardRefusesCertificateExpiredDuringLockWait"),
    ("guard refuses an expired certificate", NODES, "store.go", "if !current {\n\t\t\treturn ErrUnauthorized\n\t\t}\n\t\treturn nil",
     "if !current && false {\n\t\t\treturn ErrUnauthorized\n\t\t}\n\t\treturn nil", "TestGuardAdmitsOnlyTheCurrentCertificate"),
    ("guard checks the serial", NODES, "store.go", "WHERE node_id = $1 AND serial = $2 AND revoked_at IS NULL FOR SHARE",
     "WHERE node_id = $1 AND $2 <> '' AND revoked_at IS NULL FOR SHARE", "TestGuardAdmitsOnlyTheCurrentCertificate"),
    ("guard refuses a revoked certificate", NODES, "store.go", "serial = $2 AND revoked_at IS NULL FOR SHARE",
     "serial = $2 FOR SHARE", "TestGuardAdmitsOnlyTheCurrentCertificate"),
    ("heartbeat runs the guard", CONTROL, "../nodes/store.go", "\t\tif guard != nil {\n\t\t\tif err := guard(ctx, tx); err != nil {",
     "\t\tif guard != nil && false {\n\t\t\tif err := guard(ctx, tx); err != nil {", "TestARequestRacingARevocationChangesNothing"),
    ("queue changes run the guard", CONTROL, "../commands/store.go", "\treturn guard(ctx, tx)\n}",
     "\t_ = guard\n\treturn nil\n}", "TestARequestRacingARevocationChangesNothing"),
    ("hello heartbeat guarded", CONTROL, "control.go", "h.store.HeartbeatAs(r.Context(), h.guard(r), nodeID, in.AgentVersion, chosen)",
     "h.store.HeartbeatAs(r.Context(), nil, nodeID, in.AgentVersion, chosen)", "TestARequestRacingARevocationChangesNothing"),
    ("heartbeat guarded", CONTROL, "control.go", "h.store.HeartbeatAs(r.Context(), h.guard(r), nodeID, in.AgentVersion, in.ProtocolVersion)",
     "h.store.HeartbeatAs(r.Context(), nil, nodeID, in.AgentVersion, in.ProtocolVersion)", "TestARequestRacingARevocationChangesNothing"),
    ("poll guarded", CONTROL, "control.go", "h.cmds.Deliver(r.Context(), h.guard(r), nodeID, nil)",
     "h.cmds.Deliver(r.Context(), nil, nodeID, nil)", "TestARequestRacingARevocationChangesNothing"),
    ("ack guarded", CONTROL, "control.go", "h.cmds.AckAs(r.Context(), h.guard(r), nodeID, commands.Ack{",
     "h.cmds.AckAs(r.Context(), nil, nodeID, commands.Ack{", "TestARequestRacingARevocationChangesNothing"),
    ("stream ack guarded", CONTROL, "stream.go", "h.cmds.AckAs(ctx, guard, nodeID, ackOf(m))", "h.cmds.AckAs(ctx, nil, nodeID, ackOf(m))",
     "TestReviewRevokedStreamCannotFinalizeACommand"),
    ("stream heartbeat guarded", CONTROL, "stream.go", "h.store.HeartbeatAs(ctx, guard, nodeID, m.AgentVersion, m.ProtocolVersion)",
     "h.store.HeartbeatAs(ctx, nil, nodeID, m.AgentVersion, m.ProtocolVersion)", "TestStreamHeartbeatAfterRevocationIsRefused"),
    ("a successful write lifts its deadline", CONTROL, "stream.go", "return rc.SetWriteDeadline(time.Time{}) == nil",
     "return true", "TestAnIdleStreamOutlivesTheWriteDeadline|TestReviewSuccessfulWriteDoesNotShortenStreamSilence"),
    ("the header flush has a write deadline", CONTROL, "stream.go", "if !write(nil) { // the headers",
     "if rc.Flush() != nil { // the headers", "TestAnIdleStreamOutlivesTheWriteDeadline"),
    ("a zero write timeout means the default", CONTROL, "control.go", "if timing.StreamWrite <= 0 {", "if false {",
     "TestReviewRevokedStreamCannotFinalizeACommand"),
    ("delivery reports the open window", CMD, "store.go", "\t\t\td.Open = append(d.Open, c.ID)\n", "",
     "TestDeliveryListsTheOpenWindow"),
    ("stream keeps sent commands that are open", CONTROL, "stream.go", "return !slices.Contains(d.Open, id)",
     "return slices.Contains(d.Open, id)", "TestStreamDeliversCommandsAndAcceptsAcknowledgements"),
    # Step 6: Access State by version (ADR-0011, ADR-0020).
    ("canonical order of entries", ACCESS, "access.go", "case a.EntitlementID < b.EntitlementID:\n\t\t\treturn -1",
     "case a.EntitlementID < b.EntitlementID:\n\t\t\treturn 1", "TestCanonicalBytesAndHashAreFixed"),
    ("a newline after every entry", ACCESS, "access.go", "\t\tb.WriteByte('\\n')\n", "", "TestCanonicalBytesAndHashAreFixed"),
    ("valid_until in canonical form", ACCESS, "access.go", "if _, err := time.Parse(TimeLayout, *e.ValidUntil); err != nil {",
     "if _, err := time.Parse(TimeLayout, *e.ValidUntil); err != nil && false {", "TestApplyChangesACopyAndRefusesDivergence"),
    ("remove of an absent entry refused", ACCESS, "access.go", "if _, ok := out[op.EntitlementID]; !ok {",
     "if _, ok := out[op.EntitlementID]; !ok && false {", "TestApplyChangesACopyAndRefusesDivergence"),
    ("put of an unchanged entry refused", ACCESS, "access.go", "ok && bytes.Equal(cur.Line(), op.Entry.Line()) {",
     "ok && bytes.Equal(cur.Line(), nil) {", "TestApplyChangesACopyAndRefusesDivergence"),
    ("apply works on a copy", ACCESS, "access.go", "\tout := make(Set, len(s)+len(ops))\n\tfor k, v := range s {\n\t\tout[k] = v\n\t}",
     "\tout := s", "TestApplyChangesACopyAndRefusesDivergence"),
    ("a change waits for no instance creation", ENT, "../accessstate/store.go", "SELECT pg_advisory_xact_lock_shared(hashtextextended($1, 0))",
     "SELECT $1::text", "TestAnInstanceCreatedDuringAChangeStillGetsIt"),
    ("instance creation excludes changes", ENT, "../accessstate/store.go", "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
     "SELECT $1::text", "TestAnInstanceCreatedDuringAChangeStillGetsIt"),
    ("instances locked for a change", STATE, "store.go", "ORDER BY engine_instance_id FOR UPDATE`",
     "ORDER BY engine_instance_id`", "TestParallelChangesAreSerializedPerInstance"),
    ("an unchanged entry makes no version", STATE, "store.go",
     "if (current == nil && desired == nil) || (current != nil && desired != nil && *current == *desired) {",
     "if current == nil && desired == nil {", "TestEveryChangeIsOneVersionWithOneDelta"),
    ("only active rights are in the set", STATE, "store.go", '\tif state == "active" {\n\t\tline :=',
     '\tif state != "" {\n\t\tline :=', "TestEveryChangeIsOneVersionWithOneDelta"),
    ("a new instance holds only active rights", STATE, "store.go", "WHERE state = 'active' ORDER BY id`)",
     "ORDER BY id`)", "TestANewInstanceHoldsEveryActiveRight"),
    ("snapshot on a wrong hash", STATE, "store.go", "case seq == 0 || !ok || known != hash:",
     "case seq == 0 || !ok || len(known) != len(hash):",
     "TestAVersionThatDoesNotFitGetsASnapshot"),
    ("deltas up to the base are deleted", STATE, "store.go", "DELETE FROM mimas.access_deltas WHERE engine_instance_id = $1 AND seq <= $2",
     "DELETE FROM mimas.access_deltas WHERE engine_instance_id = $1 AND seq <= $2 - $2", "TestAVersionThatDoesNotFitGetsASnapshot"),
    ("kept deltas are bounded", STATE, "store.go", "if next-base > KeepDeltas {", "if false {",
     "TestAVersionThatDoesNotFitGetsASnapshot"),
    ("a node ahead of the panel gets nothing", STATE, "store.go", "\t\tif seq > st.seq {\n\t\t\treturn ErrReconcile\n\t\t}\n\t\tr.Seq",
     "\t\tif seq > st.seq && false {\n\t\t\treturn ErrReconcile\n\t\t}\n\t\tr.Seq", "TestAVersionThatDoesNotFitGetsASnapshot"),
    ("a confirmation needs the panel's hash", STATE, "store.go", "\t\tcase known != hash:\n\t\t\treturn ErrHashMismatch",
     "\t\tcase known != hash && false:\n\t\t\treturn ErrHashMismatch", "TestAConfirmationIsRecordedOnlyWithThePanelsHash"),
    ("a confirmation never moves back", STATE, "store.go", "\t\tcase seq <= st.applied:\n\t\t\treturn nil",
     "\t\tcase seq < 0:\n\t\t\treturn nil", "TestAConfirmationIsRecordedOnlyWithThePanelsHash"),
    ("rights change the access state", ENT, "store.go", "if err := accessstate.Changed(ctx, tx, id); err != nil {",
     "if err := func() error { _ = accessstate.Changed; return nil }(); err != nil {", "TestARightChangesTheAccessStateOfEveryInstance"),
    ("hello creates the engine instance", CONTROL, "control.go", "if err := h.access.Ensure(r.Context(), h.guard(r), nodeID); err != nil {",
     "if err := error(nil); err != nil {", "TestTheAgentFollowsTheAccessStateByVersion"),
    ("access pull guarded", CONTROL, "access.go", "h.access.Pull(r.Context(), h.guard(r), nodeID,",
     "h.access.Pull(r.Context(), nil, nodeID,", "TestARequestRacingARevocationChangesNothing"),
    ("access confirmation guarded", CONTROL, "access.go", "h.access.Applied(r.Context(), h.guard(r), nodeID,",
     "h.access.Applied(r.Context(), nil, nodeID,", "TestARequestRacingARevocationChangesNothing"),
    ("access state runs the guard", CONTROL, "../accessstate/store.go", "\treturn guard(ctx, tx)\n}",
     "\t_ = guard\n\treturn nil\n}", "TestARequestRacingARevocationChangesNothing"),
    # Codex review of PR #27: the test agent confirms again what the panel
    # has not recorded and does not hide a temporary refusal.
    ("current confirms an unrecorded version", AGENT, "agent.go", "unrecorded := a.seq > a.recorded", "unrecorded := false && a.seq > a.recorded",
     "TestReviewCurrentStateRetriesAnUnrecordedConfirmation"),
    ("a temporary refusal is an error", AGENT, "agent.go",
     'return fmt.Errorf("confirmation of version %d not recorded: %d %s", seq, status, out.Status)', "return nil",
     "TestATemporaryRefusalIsVisibleAndAConflictIsNot"),
    ("the stream announces a new version", CONTROL, "stream.go", "if notified[name] == seq {", "if true {",
     "TestTheStreamAnnouncesANewVersion"),
    # Step 7: usage ledger (ADR-0012, A0-06 semantics).
    ("a delivery is bounded", USAGE, "store.go", "if len(batches) > MaxBatches {", "if false {",
     "TestInvalidBatchesAreRefused"),
    ("a lost record carries no bytes", USAGE, "store.go", "case b.Kind == KindLost && (b.Up != 0 || b.Down != 0):", "case false:",
     "TestALostRecordMarksTheUsageUncertain"),
    ("a stored seq must come again unchanged", USAGE, "store.go", "\tif stored != b {", "\tif false {",
     "TestAStoredSeqWithOtherContentIsAConflict"),
    ("stored batches are compared", USAGE, "store.go", "\t\t\tif b.Seq <= acked {", "\t\t\tif b.Seq <= acked && false {",
     "TestAStoredSeqWithOtherContentIsAConflict"),
    ("a gap stops the delivery", USAGE, "store.go", "\t\t\tif b.Seq != acked+1 {", "\t\t\tif false {",
     "TestBatchesAreAppliedInOrderExactlyOnce"),
    ("the counter epoch never goes back", USAGE, "store.go", "if b.CounterEpoch < epoch {", "if false {",
     "TestTheCumulativeChainIsChecked"),
    ("only rights of the node's access state", USAGE, "store.go", "\t\t\t\tif !known {", "\t\t\t\tif false {",
     "TestOnlyRightsOfTheNodesAccessStateAreAccepted"),
    ("the cumulative up chain", USAGE, "store.go", "b.CumUp != last.up+b.Up ||", "false ||", "TestTheCumulativeChainIsChecked"),
    ("the cumulative down chain", USAGE, "store.go", "b.CumDown != last.down+b.Down {", "false {", "TestTheCumulativeChainIsChecked"),
    ("the chain is stored", USAGE, "store.go", "DO UPDATE SET cum_up = EXCLUDED.cum_up, cum_down = EXCLUDED.cum_down`",
     "DO NOTHING`", "TestBatchesAreAppliedInOrderExactlyOnce"),
    ("a lost record marks the usage uncertain", USAGE, "store.go", "\t\t\tif b.Kind == KindLost {\n\t\t\t\tuncertain", "\t\t\tif false {\n\t\t\t\tuncertain",
     "TestALostRecordMarksTheUsageUncertain"),
    ("one delivery of a node at a time", USAGE, "store.go", "WHERE node_id = $1 FOR UPDATE`,", "WHERE node_id = $1`,",
     "TestParallelDeliveriesOfOneNodeApplyOnce"),
    ("ledger rows in one order", USAGE, "store.go", "slices.SortFunc(rights, strings.Compare)", "_ = strings.Compare",
     "TestLedgerRowsAreLockedInOneOrder|TestLedgerRowsAreLockedInSortedOrder"),
    # Codex review of PR #28.
    ("the delivery sum never wraps", USAGE, "store.go", "if b.Up > math.MaxInt64-t.up || b.Down > math.MaxInt64-t.down {",
     "if false {", "TestReviewDeliveryTotalCannotWrapAcrossEpochs"),
    ("a finalized counter kept by the engine is skipped", AGENT, "journal.go", "ok && counters[right] == final {", "ok && len(final) == 0 {",
     "TestReviewFinalizingOneRightDoesNotStopOtherCounters"),
    ("a finalized right that moves bytes is an error", AGENT, "journal.go", "ok && counters[right] == final {", "ok && len(final) == 2 {",
     "TestFinalizeRecordsTheLastReadingAndStopsServing"),
    ("a final reading leaves the last reading", AGENT, "journal.go", "\tdelete(j.lastSeen, right)\n", "",
     "TestAFinalizedRightNeitherBlocksNorRepeats"),
    ("a reading must fit the free room", AGENT, "journal.go", "len(changes) > free {", "len(changes) > free+len(changes) {",
     "TestReviewCollectRespectsRemainingQueueCapacity|TestAReadingThatDoesNotFitIsRefusedWhole"),
    ("a restart needs room for its lost records", AGENT, "journal.go", "if len(j.pending)+len(j.served) > j.maxQueue {", "if false {",
     "TestARestartWaitsForRoomForTheLostRecords"),
    ("usage delivery runs the guard", CONTROL, "../usage/store.go", "\t\tif guard != nil {\n\t\t\tif err := guard(ctx, tx); err != nil {",
     "\t\tif guard != nil && false {\n\t\t\tif err := guard(ctx, tx); err != nil {", "TestARequestRacingARevocationChangesNothing"),
    ("usage delivery guarded", CONTROL, "usage.go", "h.usage.Ingest(r.Context(), h.guard(r), nodeID, in.Batches)",
     "h.usage.Ingest(r.Context(), nil, nodeID, in.Batches)", "TestARequestRacingARevocationChangesNothing"),
    ("the journal drops only acknowledged batches", CONTROL, "../testagent/journal.go", "return b.Seq <= out.AckedSeq })",
     "return true })", "TestUsageSimulationCountsEveryByteOnce"),
    ("a lost acknowledgement keeps the batches", CONTROL, "../testagent/journal.go", "\tif lose {\n\t\treturn 0, ErrAckLost\n\t}", "\t_ = lose",
     "TestUsageReachesTheLedgerOnceDespiteALostAck"),
    ("a restart gives lost records", AGENT, "journal.go", "j.issue(right, usage.KindLost, 0, 0, j.lastSeen[right])", "_ = right",
     "TestARestartGivesEveryServedRightALostRecordAndANewEpoch"),
    ("a restart starts a new epoch", AGENT, "journal.go", "\tj.epoch++\n", "", "TestARestartGivesEveryServedRightALostRecordAndANewEpoch"),
    ("a regressed counter is an error", AGENT, "journal.go", "\t\tif cur[0] < prev[0] || cur[1] < prev[1] {\n\t\t\treturn fmt.Errorf(\"%w: %s\", ErrCounterRegressed, right)\n\t\t}\n\t\tnext[right]",
     "\t\tif false {\n\t\t\treturn fmt.Errorf(\"%w: %s\", ErrCounterRegressed, right)\n\t\t}\n\t\tnext[right]", "TestACounterThatGoesDownOrVanishesIsAnError"),
    ("a vanished counter is an error", AGENT, "journal.go", "\t\tif _, ok := counters[right]; !ok {", "\t\tif _, ok := counters[right]; ok && !ok {",
     "TestACounterThatGoesDownOrVanishesIsAnError"),
]


def run(directory, package, pattern):
    # Every mutant adds build-cache entries; a full run once filled the 6.8 GB
    # test VPS and PostgreSQL stopped ("No space left on device"). The run
    # uses its own GOCACHE, removed at the end; -trimpath lets the copies share it.
    env = dict(os.environ, GOCACHE=CACHE, GOFLAGS=(os.environ.get("GOFLAGS", "") + " -trimpath").strip())
    return subprocess.run([GO, "test", "./" + package, "-run", "^(" + pattern + ")$", "-count=1"],
                          cwd=directory, env=env, text=True, capture_output=True, timeout=300)


def missing_tests():
    """Cases whose regression test is not in the package the mutant runs in:
    go test would find no tests and the case would prove nothing."""
    out = []
    for name, package, _, _, _, pattern in CASES:
        sources = "".join(f.read_text(encoding="utf-8") for f in (ROOT / package).glob("*_test.go"))
        for test in pattern.split("|"):
            if not re.search(r"func " + re.escape(test) + r"\(", sources):
                out.append(f"{name}: {test} is not in {package}")
    return out


def main():
    caught = skipped = 0
    survived = []
    missing = missing_tests()
    if missing:
        raise SystemExit("cases without their test in the package:\n" + "\n".join(missing))
    has_database = bool(os.environ.get("MIMAS_TEST_DATABASE_URL"))
    # MIMAS_MUTATION_FILTER=<text> runs only the cases whose name contains it
    # (a quick check while writing new cases; CI always runs all of them).
    only = os.environ.get("MIMAS_MUTATION_FILTER", "")
    for name, package, filename, original, replacement, pattern in CASES:
        if only and only not in name:
            continue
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
                # Keep going: one run lists every surviving or invalid case.
                survived.append(name)
                print("SURVIVED or invalid: " + name + "\n" + output, flush=True)
                continue
            caught += 1
            print("CAUGHT " + name, flush=True)
    total = sum(1 for c in CASES if not only or only in c[0])
    print(f"{caught}/{total} panel mutations caught" + (f", {skipped} skipped without a database" if skipped else ""))
    if survived:
        raise SystemExit("surviving or invalid mutations:\n" + "\n".join(survived))
    if os.environ.get("MIMAS_TEST_DATABASE_REQUIRED") == "1" and skipped:
        raise SystemExit("database mutations were skipped although a database is required")


CACHE = tempfile.mkdtemp(prefix="mimas-mutation-gocache-")

if __name__ == "__main__":
    try:
        main()
    finally:
        shutil.rmtree(CACHE, ignore_errors=True)
