package api

import (
	"crypto/ed25519"
	"log/slog"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"

	"github.com/1mishots/mimas/panel/internal/auth"
	"github.com/1mishots/mimas/panel/internal/epochadvance"
)

// testRecoveryKey is the recovery key of every test panel (A2 step 9б).
var testRecoveryKey = ed25519.NewKeyFromSeed([]byte("api tests: the panel recovery key"[:32]))

const advanceRestore = "6f1c2b3a-4d5e-4f60-8a7b-9c0d1e2f3a4b"

func (e *env) enterRecovery() {
	e.t.Helper()
	owner, err := pgx.Connect(testCtx(e.t), e.owner)
	if err != nil {
		e.t.Fatal(err)
	}
	defer owner.Close(testCtx(e.t))
	if _, err := owner.Exec(testCtx(e.t), `INSERT INTO mimas.recovery_mode (restore_id, backup_sha256, backup_created_at)
		VALUES ($1, repeat('ab', 32), '2026-12-01T10:00:00Z')`, advanceRestore); err != nil {
		e.t.Fatal(err)
	}
}

func (e *env) signedAdvance(nonce string, to int64) string {
	e.t.Helper()
	now := time.Now()
	signed, err := epochadvance.Sign(testRecoveryKey, epochadvance.Advance{Type: epochadvance.Type, PanelID: e.nodes.CAFingerprint(),
		RestoreID: advanceRestore, BackupSHA256: strings.Repeat("ab", 32), FromEpoch: 1, ToEpoch: to,
		IssuedAt: now.UTC().Format(epochadvance.TimeLayout), NotAfter: now.Add(time.Hour).UTC().Format(epochadvance.TimeLayout),
		Nonce: nonce, Reason: "restore drill"})
	if err != nil {
		e.t.Fatal(err)
	}
	return string(signed)
}

// ADR-0024 п. 4 (A2 step 9г): an Administrator with a fresh confirmation
// uploads the signed EpochAdvance; the panel moves to phase 2 at the new
// epoch. The route matrix (roles_test.go) keeps it to Administrators with a
// confirmation; a refused advance says why.
func TestAdministratorUploadsTheEpochAdvance(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	admin := e.login()
	signed := e.signedAdvance(strings.Repeat("1", 32), 3)
	// Outside recovery mode it is refused.
	r := e.expect(e.do("POST", "/api/v1/recovery-mode/epoch-advance", admin, map[string]string{"epoch_advance": signed}), 409, "outside the mode")
	if r.body["error"] != "epoch_advance_refused" || !strings.Contains(r.raw, "not in recovery mode") {
		t.Fatalf("outside the mode: %s", r.raw)
	}
	e.enterRecovery()
	r = e.expect(e.do("POST", "/api/v1/recovery-mode/epoch-advance", admin, map[string]string{"epoch_advance": signed}), 200, "upload")
	mark, _ := r.body["recovery_mode"].(map[string]any)
	if mark["phase"] != float64(2) || mark["restore_id"] != advanceRestore || r.body["control_epoch"] != float64(3) {
		t.Fatalf("after the upload: %s", r.raw)
	}
	r = e.expect(e.do("GET", "/api/v1/recovery-mode", admin, nil), 200, "the mode")
	if ev, _ := r.body["evidence"].(map[string]any); ev["panel_epoch"] != float64(3) {
		t.Fatalf("the panel epoch: %s", r.raw)
	}
	// The same file again: refused, with the reason and what to do.
	r = e.expect(e.do("POST", "/api/v1/recovery-mode/epoch-advance", admin, map[string]string{"epoch_advance": signed}), 409, "again")
	if next, _ := r.body["next"].(map[string]any); r.body["error"] != "epoch_advance_refused" || !strings.Contains(r.raw, "already accepted") ||
		next["ru"] == nil || next["ru"] == "" {
		t.Fatalf("a repeated advance: %s", r.raw)
	}
	e.expect(e.do("POST", "/api/v1/recovery-mode/epoch-advance", admin, map[string]any{"epoch_advance": 5}), 400, "not a string")
	e.expect(e.do("POST", "/api/v1/recovery-mode/epoch-advance", admin, map[string]any{"epoch_advance": signed, "x": 1}), 400, "unknown field")
}

func TestEpochAdvanceNeedsTheRecoveryKey(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	session := e.login()
	e.enterRecovery()
	logger := slog.New(slog.NewTextHandler(e.logs, nil))
	svc, err := auth.NewService(e.pool, auth.Hasher{Iterations: 1000}, auth.DefaultPolicy(), testKeys(t, e.pool))
	if err != nil {
		t.Fatal(err)
	}
	h, err := newAPI(svc, e.pool, e.nodes, logger, Options{WebOrigins: []string{testOrigin}}, confirmedForTests{})
	if err != nil {
		t.Fatal(err)
	}
	srv := httptest.NewServer(h)
	defer srv.Close()
	e.url = srv.URL
	r := e.expect(e.do("POST", "/api/v1/recovery-mode/epoch-advance", session, map[string]string{"epoch_advance": e.signedAdvance(strings.Repeat("2", 32), 2)}),
		503, "no key")
	if r.body["error"] != "recovery_key_not_configured" {
		t.Fatalf("without the key: %s", r.raw)
	}
}
