package api

import (
	"testing"

	"github.com/jackc/pgx/v5"

	"github.com/1mishots/mimas/panel/internal/auth"
)

// ADR-0024 п. 3 (A2 step 8в): every role's session sees whether the panel
// is in recovery mode, so the web interface shows it on every page. The
// mark is public: the restore id, the hash of the backup, when the backup
// was made, the phase and when the mode began.
func TestEveryRoleSeesTheRecoveryMode(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	admin := e.login()
	if _, err := e.svc.CreateAdmin(testCtx(t), "read-only", password, auth.RoleReadOnly); err != nil {
		t.Fatal(err)
	}
	reader := e.sessionFor("read-only")
	r := e.expect(e.do("GET", "/api/v1/recovery-mode", reader, nil), 200, "not in recovery mode")
	if mark, ok := r.body["recovery_mode"]; !ok || mark != nil {
		t.Fatalf("no mark must be an explicit null: %s", r.raw)
	}

	owner, err := pgx.Connect(testCtx(t), e.owner)
	if err != nil {
		t.Fatal(err)
	}
	defer owner.Close(testCtx(t))
	const id = "6f1c2b3a-4d5e-4f60-8a7b-9c0d1e2f3a4b"
	if _, err := owner.Exec(testCtx(t), `INSERT INTO mimas.recovery_mode (restore_id, backup_sha256, backup_created_at)
		VALUES ($1, repeat('ab', 32), '2026-12-01T10:00:00Z')`, id); err != nil {
		t.Fatal(err)
	}
	for _, session := range []string{admin, reader} {
		r = e.expect(e.do("GET", "/api/v1/recovery-mode", session, nil), 200, "in recovery mode")
		mark, _ := r.body["recovery_mode"].(map[string]any)
		if mark["restore_id"] != id || mark["backup_sha256"] != "abababababababababababababababababababababababababababababababab" ||
			mark["backup_created_at"] != "2026-12-01T10:00:00Z" || mark["phase"] != float64(1) || mark["started_at"] == "" || mark["started_at"] == nil {
			t.Fatalf("the mark: %s", r.raw)
		}
	}
}
