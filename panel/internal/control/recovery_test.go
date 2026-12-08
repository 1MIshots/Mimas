package control

import (
	"encoding/base64"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"

	"github.com/1mishots/mimas/panel/internal/accessstate"
	"github.com/1mishots/mimas/panel/internal/commands"
	"github.com/1mishots/mimas/panel/internal/leases"
	"github.com/1mishots/mimas/panel/internal/nodes"
)

// asOwner runs sql as the owner of the schema: restore sets the recovery mode
// mark that way, and only step 9 will lift it from the panel.
func (e *env) asOwner(sql string) {
	e.t.Helper()
	conn, err := pgx.Connect(testCtx(e.t), e.owner)
	if err != nil {
		e.t.Fatal(err)
	}
	defer conn.Close(testCtx(e.t))
	if _, err := conn.Exec(testCtx(e.t), sql); err != nil {
		e.t.Fatal(err)
	}
}

const (
	enterRecovery = `INSERT INTO mimas.recovery_mode (restore_id, backup_sha256, backup_created_at)
		VALUES (gen_random_uuid(), repeat('ab', 32), now() - interval '1 day')`
	leaveRecovery = `DELETE FROM mimas.recovery_mode`
)

// ADR-0024 п. 3 over the control endpoint: in recovery mode the panel hands
// out nothing — no Access State, no lease, no command, no enrollment —
// while it still takes in hello, heartbeats, acknowledgements and usage.
// Stores made anew on a new pool, as after a restart of the panel, refuse
// too: the mark lives in the database.
func TestNothingIsHandedOutInRecoveryMode(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	alice := e.grant("alice", "active", 1)
	id, cert := e.streamingNode("eu-1")
	c := e.client(&cert, 0)
	queued := e.queue(id, 1)
	spare := e.node("eu-2")
	token, _, err := e.store.IssueEnrollmentToken(testCtx(t), spare, time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	_, csr := nodeKey(t)
	enroll := map[string]string{"token": token, "csr": base64.StdEncoding.EncodeToString(csr)}

	e.asOwner(enterRecovery)
	refused := map[string]map[string]any{
		"/v1/commands/poll": {},
		"/v1/access/pull":   {"engine_instance": "xray", "seq": 0},
		"/v1/leases":        {"engine_instance": "xray", "rights": []map[string]any{{"entitlement_id": alice, "version": 1}}},
	}
	for path, body := range refused {
		if status, out := e.post(c, path, body); status != 409 || out["error"] != "recovery_mode" {
			t.Errorf("%s in recovery mode: %d %v", path, status, out)
		}
	}
	if status, out := e.post(e.client(nil, 0), "/v1/enroll", enroll); status != 409 || out["error"] != "recovery_mode" {
		t.Errorf("enrollment in recovery mode: %d %v", status, out)
	}
	if reason := e.openStream(&cert).ended(3 * time.Second); reason != "recovery_mode" {
		t.Errorf("stream in recovery mode: %q", reason)
	}
	// Taken in: evidence and usage only add what the node knows.
	for path, body := range map[string]map[string]any{
		"/v1/hello":        {"control_epoch": 1, "protocol_versions": []int{1}, "agent_version": "0.1.0", "command_kinds": []string{"ping"}},
		"/v1/heartbeat":    {"protocol_version": 1, "agent_version": "0.1.0"},
		"/v1/usage":        {"batches": []any{}},
		"/v1/commands/ack": {"acks": []any{}},
	} {
		if status, out := e.post(c, path, body); status != 200 {
			t.Errorf("%s in recovery mode: %d %v", path, status, out)
		}
	}
	if got := e.state(id, queued.Seq); got.State != commands.StateQueued {
		t.Fatalf("the queued command in recovery mode: %+v", got)
	}

	// A panel started again on the same database, with new stores.
	pool := e.pool
	if _, err := accessstate.New(pool).Pull(testCtx(t), nil, id, "xray", 0, ""); err == nil {
		t.Error("a new Access State store handed out a snapshot")
	}
	if _, err := leases.New(pool, time.Hour).Issue(testCtx(t), nil, id, "xray", []leases.Request{{EntitlementID: alice, Version: 1}}); err == nil {
		t.Error("a new lease store issued a lease")
	}
	if _, err := commands.New(pool).Deliver(testCtx(t), nil, id, nil); err == nil {
		t.Error("a new command store delivered")
	}
	if _, err := nodes.New(pool, e.ca).Enroll(testCtx(t), token, csr); err == nil {
		t.Error("a new node store enrolled")
	}

	// Leaving the mode (step 9) hands out again, and the refused enrollment
	// did not spend its token.
	e.asOwner(leaveRecovery)
	for path, body := range refused {
		if status, out := e.post(c, path, body); status != 200 {
			t.Errorf("%s after recovery mode: %d %v", path, status, out)
		}
	}
	if status, out := e.post(e.client(nil, 0), "/v1/enroll", enroll); status != 200 || out["node_id"] != spare {
		t.Errorf("enrollment after recovery mode: %d %v", status, out)
	}
	if got := e.state(id, queued.Seq); got.State != commands.StateDelivered {
		t.Fatalf("the command after recovery mode: %+v", got)
	}
}
