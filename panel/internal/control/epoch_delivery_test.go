package control

import (
	"strings"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/epochadvance"
	"github.com/1mishots/mimas/panel/internal/recovery"
)

// advanceTo signs an EpochAdvance from the panel's epoch to `to` for the
// current restore with the test recovery key and uploads it as the API
// does (A2 step 9г). It returns the signed file.
func (e *env) advanceTo(to int64) string {
	e.t.Helper()
	var restoreID, sha string
	var from int64
	if err := e.pool.QueryRow(testCtx(e.t), `SELECT m.restore_id::text, m.backup_sha256, c.epoch
		FROM mimas.recovery_mode m CROSS JOIN mimas.control_epoch c`).Scan(&restoreID, &sha, &from); err != nil {
		e.t.Fatal(err)
	}
	now := time.Now().UTC()
	signed, err := epochadvance.Sign(e.recoveryPrivate, epochadvance.Advance{Type: epochadvance.Type, PanelID: e.store.CAFingerprint(),
		RestoreID: restoreID, BackupSHA256: sha, FromEpoch: from, ToEpoch: to, IssuedAt: now.Format(epochadvance.TimeLayout),
		NotAfter: now.Add(time.Hour).Format(epochadvance.TimeLayout), Nonce: strings.Repeat("c", 32), Reason: "test"})
	if err != nil {
		e.t.Fatal(err)
	}
	if _, err := recovery.AdvanceEpoch(testCtx(e.t), e.pool, e.recovery, e.store.CAFingerprint(), signed, now); err != nil {
		e.t.Fatal(err)
	}
	return string(signed)
}

func (e *env) nodeEpoch(id string) int64 {
	e.t.Helper()
	var epoch int64
	if err := e.pool.QueryRow(testCtx(e.t), `SELECT control_epoch FROM mimas.nodes WHERE id = $1`, id).Scan(&epoch); err != nil {
		e.t.Fatal(err)
	}
	return epoch
}

// In phase 2 a node still at the old epoch gets the accepted EpochAdvance
// with the refusal of its hello (ADR-0024 п. 4, A2 step 9д): it checks the
// file with the key it pinned, takes the new epoch and says hello again.
// The panel records it at the new epoch; nothing else is handed out yet.
func TestNodeTakesTheEpochAdvanceOnHello(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	a := e.agent("eu-1")
	_, cert := e.streamingNode("eu-2")
	e.asOwner(enterRecovery)
	signed := e.advanceTo(5)

	if err := a.Hello(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	if a.Epoch() != 5 || e.nodeEpoch(a.NodeID) != 5 {
		t.Fatalf("agent at %d, panel records %d", a.Epoch(), e.nodeEpoch(a.NodeID))
	}
	if _, reported := e.evidenceOf(a.NodeID); reported == nil || reported.ControlEpoch != 5 {
		t.Fatalf("evidence at the new epoch: %+v", reported)
	}
	// Still in recovery mode: no command is handed out.
	if _, err := a.PollCommands(testCtx(t)); err == nil || !strings.Contains(err.Error(), "409") {
		t.Fatalf("poll in phase 2: %v", err)
	}
	// The file the node got is the one the panel accepted, unchanged.
	status, out := e.post(e.client(&cert, 0), "/v1/hello", map[string]any{"control_epoch": 1, "protocol_versions": []int{1},
		"agent_version": "0.1.0", "command_kinds": []string{"ping"}})
	if status != 409 || out["error"] != "epoch_behind" || out["epoch_advance"] != signed {
		t.Fatalf("hello at the old epoch: %d %v", status, out)
	}
}

// A poll and the stream carry it too: a node that reconnects with a poll
// or a stream at the old epoch is not left without a way forward.
func TestNodeTakesTheEpochAdvanceOnPollAndStream(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	polling := e.agent("eu-1")
	streaming := e.agent("eu-2")
	e.asOwner(enterRecovery)
	e.advanceTo(5)

	if _, err := polling.PollCommands(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	if polling.Epoch() != 5 || e.nodeEpoch(polling.NodeID) != 5 {
		t.Fatalf("poll: agent at %d, panel records %d", polling.Epoch(), e.nodeEpoch(polling.NodeID))
	}
	reason, err := streaming.Stream(testCtx(t), time.Second)
	if err != nil || reason != "epoch_behind" {
		t.Fatalf("stream: %q %v", reason, err)
	}
	if streaming.Epoch() != 5 {
		t.Fatalf("stream: agent at %d", streaming.Epoch())
	}
	if err := streaming.Hello(testCtx(t)); err != nil || e.nodeEpoch(streaming.NodeID) != 5 {
		t.Fatalf("hello after the stream: %v, panel records %d", err, e.nodeEpoch(streaming.NodeID))
	}
}

// Only an accepted advance of the current restore goes out, and only in
// phase 2: a node behind the panel outside recovery mode, or in phase 1,
// gets the plain refusal.
func TestNoEpochAdvanceWithoutAnAcceptedOne(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	_, cert := e.streamingNode("eu-1")
	c := e.client(&cert, 0)
	hello := map[string]any{"control_epoch": 1, "protocol_versions": []int{1}, "agent_version": "0.1.0", "command_kinds": []string{"ping"}}
	e.asOwner(`UPDATE mimas.control_epoch SET epoch = 2`)
	for _, phase := range []string{"outside recovery mode", "phase 1"} {
		if phase == "phase 1" {
			e.asOwner(enterRecovery)
		}
		status, out := e.post(c, "/v1/hello", hello)
		if _, has := out["epoch_advance"]; status != 409 || out["error"] != "epoch_behind" || has {
			t.Fatalf("%s: %d %v", phase, status, out)
		}
		status, out = e.post(c, "/v1/commands/poll", map[string]any{})
		if _, has := out["epoch_advance"]; status != 409 || has {
			t.Fatalf("%s poll: %d %v", phase, status, out)
		}
	}
}
