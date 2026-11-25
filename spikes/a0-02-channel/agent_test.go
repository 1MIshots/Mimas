package channel

import (
	"crypto/ed25519"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"testing"
	"time"
)

var t0 = time.Date(2026, 11, 25, 12, 0, 0, 0, time.UTC)

type testNode struct {
	agent    *Agent
	store    Store
	applied  []string // command IDs in execution order
	recovery ed25519.PrivateKey
	now      time.Time
}

func newTestNode(t *testing.T, store Store) *testNode {
	t.Helper()
	pub, priv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	n := &testNode{store: store, recovery: priv, now: t0}
	n.agent = n.boot(t, pub)
	return n
}

func (n *testNode) boot(t *testing.T, pub ed25519.PublicKey) *Agent {
	t.Helper()
	a, err := NewAgent(AgentConfig{
		NodeID: "node-a",
		Store:  n.store,
		Handlers: map[string]Handler{
			"apply_access_delta": func(c Command, st *NodeState) error {
				n.applied = append(n.applied, c.CommandID)
				st.AccessStateVersion++
				return nil
			},
			"broken": func(c Command, st *NodeState) error { return errors.New("engine refused config") },
		},
		RecoveryPub: pub,
		MaxSkew:     2 * time.Minute,
		Now:         func() time.Time { return n.now },
	})
	if err != nil {
		t.Fatal(err)
	}
	return a
}

func (n *testNode) restart(t *testing.T) {
	t.Helper()
	n.agent = n.boot(t, n.recovery.Public().(ed25519.PublicKey))
}

func cmd(epoch, seq uint64, id, kind string) Envelope {
	p := json.RawMessage(fmt.Sprintf(`{"to_version":%d}`, seq))
	return Envelope{
		ProtocolVersion: ProtocolVersion, ControlEpoch: epoch, NodeID: "node-a",
		MessageID: "m-" + id, IssuedAt: t0, Type: TypeCommand,
		Command: &Command{CommandID: id, Seq: seq, Deadline: t0.Add(time.Minute), Kind: kind,
			Checksum: PayloadChecksum(p), Payload: p},
	}
}

func ackOf(t *testing.T, a *Agent, env Envelope) *Ack {
	t.Helper()
	reply, err := a.Handle(env)
	if err != nil {
		t.Fatalf("Handle(%s): %v", env.MessageID, err)
	}
	if reply == nil || reply.Ack == nil {
		t.Fatalf("Handle(%s): no ack", env.MessageID)
	}
	return reply.Ack
}

func wantState(t *testing.T, ack *Ack, state string) {
	t.Helper()
	if ack.State != state {
		t.Fatalf("command %s: want %s, got %s (%s)", ack.CommandID, state, ack.State, ack.Reason)
	}
}

func TestAppliesValidCommand(t *testing.T) {
	n := newTestNode(t, &MemStore{})
	wantState(t, ackOf(t, n.agent, cmd(0, 1, "c1", "apply_access_delta")), StateApplied)
	if len(n.applied) != 1 || n.agent.State().LastSeq != 1 || n.agent.State().AccessStateVersion != 1 {
		t.Fatalf("state after apply: %+v applied=%v", n.agent.State(), n.applied)
	}
}

func TestRejectsWrongRecipient(t *testing.T) {
	n := newTestNode(t, &MemStore{})
	e := cmd(0, 1, "c1", "apply_access_delta")
	e.NodeID = "node-b"
	wantState(t, ackOf(t, n.agent, e), StateRejected)
	if len(n.applied) != 0 {
		t.Fatal("executed a command addressed to another node")
	}
}

func TestRedeliveryDoesNotReExecute(t *testing.T) {
	n := newTestNode(t, &MemStore{})
	e := cmd(0, 1, "c1", "apply_access_delta")
	first := ackOf(t, n.agent, e)
	second := ackOf(t, n.agent, e)
	wantState(t, second, StateApplied)
	if *first != *second || len(n.applied) != 1 {
		t.Fatalf("redelivery changed result or re-executed: %v %v applied=%v", first, second, n.applied)
	}
}

func TestIdempotencySurvivesRestart(t *testing.T) {
	store := &MemStore{}
	n := newTestNode(t, store)
	ackOf(t, n.agent, cmd(0, 1, "c1", "apply_access_delta"))
	n.restart(t)
	wantState(t, ackOf(t, n.agent, cmd(0, 1, "c1", "apply_access_delta")), StateApplied)
	if len(n.applied) != 1 {
		t.Fatal("command re-executed after restart")
	}
}

func TestGapIsRejectedThenFilled(t *testing.T) {
	n := newTestNode(t, &MemStore{})
	wantState(t, ackOf(t, n.agent, cmd(0, 2, "c2", "apply_access_delta")), StateRejected)
	wantState(t, ackOf(t, n.agent, cmd(0, 1, "c1", "apply_access_delta")), StateApplied)
	wantState(t, ackOf(t, n.agent, cmd(0, 2, "c2", "apply_access_delta")), StateApplied)
	if fmt.Sprint(n.applied) != "[c1 c2]" {
		t.Fatalf("order: %v", n.applied)
	}
}

func TestStaleSeqWithUnknownIDRejected(t *testing.T) {
	n := newTestNode(t, &MemStore{})
	ackOf(t, n.agent, cmd(0, 1, "c1", "apply_access_delta"))
	wantState(t, ackOf(t, n.agent, cmd(0, 1, "c1-forged", "apply_access_delta")), StateRejected)
	if len(n.applied) != 1 {
		t.Fatal("replayed sequence number executed")
	}
}

func TestChecksumMismatchFails(t *testing.T) {
	n := newTestNode(t, &MemStore{})
	e := cmd(0, 1, "c1", "apply_access_delta")
	e.Command.Payload = json.RawMessage(`{"to_version":999}`)
	wantState(t, ackOf(t, n.agent, e), StateRejected)
	if len(n.applied) != 0 {
		t.Fatal("tampered payload executed")
	}
}

func TestExpiredDeadlineFailsWithoutExecution(t *testing.T) {
	n := newTestNode(t, &MemStore{})
	n.now = t0.Add(90 * time.Second) // after deadline, within skew
	ack := ackOf(t, n.agent, cmd(0, 1, "c1", "apply_access_delta"))
	wantState(t, ack, StateFailed)
	if len(n.applied) != 0 {
		t.Fatal("expired command executed")
	}
	// The sequence slot is consumed, so the next command is not blocked.
	n.now = t0
	wantState(t, ackOf(t, n.agent, cmd(0, 2, "c2", "apply_access_delta")), StateApplied)
}

func TestUnknownKindRejected(t *testing.T) {
	n := newTestNode(t, &MemStore{})
	wantState(t, ackOf(t, n.agent, cmd(0, 1, "c1", "shell")), StateRejected)
}

func TestHandlerErrorIsFailedAndNotRetried(t *testing.T) {
	n := newTestNode(t, &MemStore{})
	wantState(t, ackOf(t, n.agent, cmd(0, 1, "c1", "broken")), StateFailed)
	wantState(t, ackOf(t, n.agent, cmd(0, 1, "c1", "broken")), StateFailed)
}

func TestClockSkewRejected(t *testing.T) {
	n := newTestNode(t, &MemStore{})
	n.now = t0.Add(-10 * time.Minute)
	wantState(t, ackOf(t, n.agent, cmd(0, 1, "c1", "apply_access_delta")), StateRejected)
}

func TestUnsupportedProtocolVersionRejected(t *testing.T) {
	n := newTestNode(t, &MemStore{})
	e := cmd(0, 1, "c1", "apply_access_delta")
	e.ProtocolVersion = ProtocolVersion + 1
	wantState(t, ackOf(t, n.agent, e), StateRejected)
}

// --- control epoch (MIM-NODE-007) ---

func advance(n *testNode, epoch uint64, key ed25519.PrivateKey) Envelope {
	ea := EpochAdvance{NodeID: "node-a", NewEpoch: epoch, IssuedAt: n.now}
	ea.Signature = ed25519.Sign(key, ea.SigningBytes())
	return Envelope{ProtocolVersion: ProtocolVersion, ControlEpoch: epoch, NodeID: "node-a",
		MessageID: fmt.Sprintf("adv-%d", epoch), IssuedAt: n.now, Type: TypeEpochAdvance, EpochAdvance: &ea}
}

func TestHigherEpochNeedsSignedAdvance(t *testing.T) {
	n := newTestNode(t, &MemStore{})
	wantState(t, ackOf(t, n.agent, cmd(1, 1, "c1", "apply_access_delta")), StateRejected)
	if len(n.applied) != 0 || n.agent.State().Epoch != 0 {
		t.Fatal("unsigned higher epoch accepted")
	}
}

func TestForgedAdvanceRejected(t *testing.T) {
	n := newTestNode(t, &MemStore{})
	_, other, _ := ed25519.GenerateKey(rand.Reader)
	if _, err := n.agent.Handle(advance(n, 1, other)); err == nil {
		t.Fatal("advance signed by a foreign key accepted")
	}
	if n.agent.State().Epoch != 0 {
		t.Fatal("epoch changed")
	}
}

func TestAdvanceFencesOldEpochAndPersists(t *testing.T) {
	store := &MemStore{}
	n := newTestNode(t, store)
	ackOf(t, n.agent, cmd(0, 1, "c1", "apply_access_delta"))
	if _, err := n.agent.Handle(advance(n, 1, n.recovery)); err != nil {
		t.Fatalf("valid advance: %v", err)
	}
	n.restart(t)
	if st := n.agent.State(); st.Epoch != 1 || st.LastSeq != 0 {
		t.Fatalf("after advance+restart: %+v", st)
	}
	// An old panel (restored from backup) keeps sending epoch 0 commands.
	wantState(t, ackOf(t, n.agent, cmd(0, 2, "old-c2", "apply_access_delta")), StateRejected)
	// The new panel starts a fresh sequence in epoch 1.
	wantState(t, ackOf(t, n.agent, cmd(1, 1, "new-c1", "apply_access_delta")), StateApplied)
	// Replaying the advance or a lower one changes nothing.
	if _, err := n.agent.Handle(advance(n, 1, n.recovery)); err == nil {
		t.Fatal("non-increasing advance accepted")
	}
	if fmt.Sprint(n.applied) != "[c1 new-c1]" {
		t.Fatalf("applied: %v", n.applied)
	}
}

// --- crash between accept and result ---

type failingStore struct {
	inner  Store
	saves  int
	failAt int
}

func (f *failingStore) Load() (NodeState, error) { return f.inner.Load() }
func (f *failingStore) Save(s NodeState) error {
	f.saves++
	if f.saves == f.failAt {
		return errors.New("disk gone")
	}
	return f.inner.Save(s)
}

func TestCrashAfterAcceptNeedsReconcile(t *testing.T) {
	inner := &MemStore{}
	fs := &failingStore{inner: inner, failAt: 2} // save #1 = accepted intent, #2 = result
	n := newTestNode(t, fs)
	if _, err := n.agent.Handle(cmd(0, 1, "c1", "apply_access_delta")); err == nil {
		t.Fatal("ack sent although the result was not persisted")
	}
	executed := len(n.applied)
	n.store = inner
	n.restart(t)
	wantState(t, ackOf(t, n.agent, cmd(0, 1, "c1", "apply_access_delta")), StateNeedsCheck)
	if len(n.applied) != executed {
		t.Fatal("command blindly re-executed after crash")
	}
}
