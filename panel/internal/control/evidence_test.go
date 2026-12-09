package control

import (
	"strings"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"

	"github.com/1mishots/mimas/panel/internal/recovery"
	"github.com/1mishots/mimas/panel/internal/testagent"
)

func (e *env) evidenceOf(id string) (*recovery.Report, *recovery.ReportedEvidence) {
	e.t.Helper()
	r, err := recovery.EvidenceReport(testCtx(e.t), e.pool)
	if err != nil {
		e.t.Fatal(err)
	}
	if r == nil {
		e.t.Fatal("no evidence report in recovery mode")
	}
	for _, n := range r.Nodes {
		if n.NodeID == id {
			return r, n.Evidence
		}
	}
	e.t.Fatalf("node %s is not in the report", id)
	return nil, nil
}

// In recovery mode hello carries the node's evidence (ADR-0024 п. 3): the
// test agent reports the Access State it confirmed and the highest command
// number it accepted, and the panel records them for the current restore.
func TestHelloReportsEvidenceInRecoveryMode(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	e.grant("alice", "active", 1)
	a := e.agent("eu-1")
	if err := a.Sync(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	e.queue(a.NodeID, 1)
	e.queue(a.NodeID, 2)
	if _, err := a.PollCommands(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	// A command taken out of order (3 and 4 not yet seen) is above the
	// high-water mark: the node still reports it as the highest it knows.
	if _, _, err := a.ApplyCommand(testagent.CommandMsg{ID: "out-of-order", Seq: 5, Epoch: 1, Deadline: time.Now().Add(time.Hour)}); err != nil {
		t.Fatal(err)
	}
	if hwm, _ := a.CommandJournal(); hwm != 2 {
		t.Fatalf("high-water mark %d", hwm)
	}
	version, hash, _ := a.State()
	if version < 1 || hash == "" {
		t.Fatalf("the agent applied nothing: %d %q", version, hash)
	}
	// Before the mode nothing is recorded.
	var rows int
	if err := e.pool.QueryRow(testCtx(t), `SELECT count(*) FROM mimas.node_evidence`).Scan(&rows); err != nil || rows != 0 {
		t.Fatalf("evidence outside recovery mode: %d %v", rows, err)
	}
	e.asOwner(enterRecovery)
	if err := a.Hello(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	r, got := e.evidenceOf(a.NodeID)
	if got == nil {
		t.Fatalf("no evidence recorded: %+v", r)
	}
	if got.ControlEpoch != 1 || got.CommandSeq != 5 || len(got.AccessStates) != 1 ||
		got.AccessStates[0].Instance != "xray" || got.AccessStates[0].Version != version || got.AccessStates[0].Hash != hash {
		t.Fatalf("evidence %+v, agent at %d %s", got, version, hash)
	}
	if r.Reported != 1 || r.MaxEpoch != 1 {
		t.Fatalf("report %+v", r)
	}
}

// A node at another epoch than the restored panel's is still heard: its
// epoch and evidence are recorded although the hello is answered with the
// epoch conflict (ADR-0024 п. 3, п. 4: the new epoch must be above it).
func TestHelloAtAnotherEpochIsEvidence(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	id, cert := e.streamingNode("eu-1")
	e.asOwner(enterRecovery)
	c := e.client(&cert, 0)
	hello := func(epoch int64, evidence any) (int, map[string]any) {
		body := map[string]any{"control_epoch": epoch, "protocol_versions": []int{1}, "agent_version": "0.1.0", "command_kinds": []string{"ping"}}
		if evidence != nil {
			body["evidence"] = evidence
		}
		return e.post(c, "/v1/hello", body)
	}
	if status, out := hello(6, map[string]any{"command_seq": 40, "usage_counter_epoch": 2, "usage_seq": 17,
		"access_states": []map[string]any{{"instance": "xray", "version": 9, "hash": strings.Repeat("e", 64)}}}); status != 409 {
		t.Fatalf("hello at a higher epoch: %d %v", status, out)
	}
	r, got := e.evidenceOf(id)
	if got == nil || got.ControlEpoch != 6 || got.CommandSeq != 40 || got.UsageCounterEpoch != 2 || got.UsageSeq != 17 ||
		got.AccessStates[0].Version != 9 || r.MaxEpoch != 6 {
		t.Fatalf("evidence at another epoch: %+v %+v", got, r)
	}
	// Malformed evidence is refused as a whole.
	if status, out := hello(1, map[string]any{"command_seq": -1}); status != 400 {
		t.Fatalf("malformed evidence: %d %v", status, out)
	}
	if status, out := hello(1, map[string]any{"command_seq": 1, "unknown": 1}); status != 400 {
		t.Fatalf("unknown evidence field: %d %v", status, out)
	}
	// An older agent sends no evidence: hello is answered, nothing changes.
	if status, out := hello(1, nil); status != 200 {
		t.Fatalf("hello without evidence: %d %v", status, out)
	}
	if _, again := e.evidenceOf(id); again.CommandSeq != 40 || again.ControlEpoch != 6 {
		t.Fatalf("evidence changed: %+v", again)
	}
}

// An EpochAdvance takes the epoch only after every hello in flight: hello
// reads the panel's epoch FOR SHARE, the owner's function takes it FOR
// UPDATE. A hello that started before waits for the advance to finish; it
// is never recorded at the old epoch while the new one is being chosen
// (ADR-0024 п. 4: the new epoch must be above every known one).
func TestHelloWaitsForAnEpochAdvanceInFlight(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	_, cert := e.streamingNode("eu-1")
	e.asOwner(enterRecovery)
	conn, err := pgx.Connect(testCtx(t), e.owner)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close(testCtx(t))
	tx, err := conn.Begin(testCtx(t))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := tx.Exec(testCtx(t), `SELECT mimas.recovery_accept_advance(restore_id, backup_sha256, 1, 5, repeat('c', 32),
		now(), now() + interval '1 hour', 'test', 'f') FROM mimas.recovery_mode`); err != nil {
		t.Fatal(err)
	}
	done := make(chan int, 1)
	go func() {
		status, _ := e.post(e.client(&cert, 0), "/v1/hello", map[string]any{"control_epoch": 1, "protocol_versions": []int{1},
			"agent_version": "0.1.0", "command_kinds": []string{"ping"}})
		done <- status
	}()
	select {
	case status := <-done:
		t.Fatalf("hello answered %d while the epoch advance was in flight", status)
	case <-time.After(700 * time.Millisecond):
	}
	if err := tx.Commit(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	// After the advance the node at the old epoch is behind the panel.
	if status := <-done; status != 409 {
		t.Fatalf("hello after the advance: %d", status)
	}
}
