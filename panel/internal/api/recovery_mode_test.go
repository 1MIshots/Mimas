package api

import (
	"strings"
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

// ADR-0024 п. 4, п. 8 (A2 step 9в): in recovery mode the administrator sees
// the evidence the nodes reported before signing an EpochAdvance — the
// panel's epoch, the highest known epoch and which nodes reported.
func TestRecoveryModeShowsTheNodesEvidence(t *testing.T) {
	e := newEnv(t)
	e.setUp()
	admin := e.login()
	r := e.expect(e.do("GET", "/api/v1/recovery-mode", admin, nil), 200, "not in recovery mode")
	if ev, ok := r.body["evidence"]; !ok || ev != nil {
		t.Fatalf("no evidence outside recovery mode must be an explicit null: %s", r.raw)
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
	var reported, silent string
	if err := owner.QueryRow(testCtx(t), `INSERT INTO mimas.nodes (name) VALUES ('eu-1') RETURNING id::text`).Scan(&reported); err != nil {
		t.Fatal(err)
	}
	if err := owner.QueryRow(testCtx(t), `INSERT INTO mimas.nodes (name) VALUES ('eu-2') RETURNING id::text`).Scan(&silent); err != nil {
		t.Fatal(err)
	}
	if _, err := owner.Exec(testCtx(t), `INSERT INTO mimas.node_evidence (node_id, restore_id, control_epoch, command_seq, usage_counter_epoch, usage_seq, reported_at)
		VALUES ($1, $2, 4, 12, 2, 30, '2026-12-02T08:00:00+03:00')`, reported, id); err != nil {
		t.Fatal(err)
	}
	if _, err := owner.Exec(testCtx(t), `INSERT INTO mimas.node_evidence_access (node_id, restore_id, instance, version, hash)
		VALUES ($1, $2, 'xray', 7, repeat('c', 64))`, reported, id); err != nil {
		t.Fatal(err)
	}
	r = e.expect(e.do("GET", "/api/v1/recovery-mode", admin, nil), 200, "in recovery mode")
	ev, _ := r.body["evidence"].(map[string]any)
	if ev["restore_id"] != id || ev["panel_epoch"] != float64(1) || ev["max_epoch"] != float64(4) ||
		ev["nodes_total"] != float64(2) || ev["nodes_reported"] != float64(1) {
		t.Fatalf("evidence: %s", r.raw)
	}
	nodes, _ := ev["nodes"].([]any)
	if len(nodes) != 2 {
		t.Fatalf("nodes: %s", r.raw)
	}
	first, _ := nodes[0].(map[string]any)
	second, _ := nodes[1].(map[string]any)
	got, _ := first["evidence"].(map[string]any)
	states, _ := got["access_states"].([]any)
	if first["node_id"] != reported || first["name"] != "eu-1" || got["control_epoch"] != float64(4) || got["command_seq"] != float64(12) ||
		got["usage_counter_epoch"] != float64(2) || got["usage_seq"] != float64(30) || got["reported_at"] != "2026-12-02T05:00:00Z" || len(states) != 1 {
		t.Fatalf("reported node: %s", r.raw)
	}
	if state, _ := states[0].(map[string]any); state["instance"] != "xray" || state["version"] != float64(7) || state["hash"] != strings.Repeat("c", 64) {
		t.Fatalf("access evidence: %s", r.raw)
	}
	if second["node_id"] != silent || second["evidence"] != nil {
		t.Fatalf("silent node: %s", r.raw)
	}
}
