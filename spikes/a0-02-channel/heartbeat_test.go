package channel

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func seedWorking(t *testing.T, n *node) string {
	t.Helper()
	hash := PayloadChecksum([]byte("normalized test access state"))
	state := n.client.Agent.State()
	state.ConfigRevision = "working"
	state.AccessStateVersion = 17
	state.AccessHash = hash
	state.ApplyStatus = StateApplied
	if err := n.client.Agent.commit(state); err != nil {
		t.Fatal(err)
	}
	return hash
}

func TestHeartbeatIdleStreamAndPolling(t *testing.T) {
	for _, polling := range []bool{false, true} {
		t.Run(map[bool]string{false: "stream", true: "polling"}[polling], func(t *testing.T) {
			h := newHarness(t, PanelConfig{StreamDisabled: polling, HeartbeatTimeout: time.Second})
			n := h.enroll("node-a")
			hash := seedWorking(t, n)
			n.client.HeartbeatInterval = 20 * time.Millisecond
			ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
			done := make(chan error, 1)
			go func() {
				done <- n.client.Run(ctx, RunConfig{PollInterval: time.Second, BackoffBase: time.Millisecond, BackoffMax: 10 * time.Millisecond})
			}()
			deadline := time.Now().Add(time.Second)
			var status NodeStatus
			for time.Now().Before(deadline) {
				status, _ = h.panel.NodeStatus(n.id)
				if status.Received >= 2 {
					break
				}
				time.Sleep(5 * time.Millisecond)
			}
			cancel()
			select {
			case <-done:
			case <-time.After(time.Second):
				t.Fatal("heartbeat loop did not stop")
			}
			if status.Received < 2 || !status.Online || !status.TimeReliable || status.ConfigRevision != "working" || status.AccessStateVersion != 17 || status.AccessHash != hash || status.ApplyStatus != StateApplied {
				t.Fatalf("idle node did not report applied state periodically: %+v", status)
			}
			if len(n.appliedIDs()) != 0 {
				t.Fatal("heartbeat executed a command")
			}
		})
	}
}

func TestHeartbeatClockDriftIsDistinctFromLiveness(t *testing.T) {
	h := newHarness(t, PanelConfig{MaxClockSkew: time.Second})
	n := h.enroll("node-a")
	seedWorking(t, n)
	n.client.Now = func() time.Time { return time.Now().Add(5 * time.Minute) }
	if _, err := n.client.PollOnce(context.Background(), nil); err != nil {
		t.Fatal(err)
	}
	status, ok := h.panel.NodeStatus(n.id)
	if !ok || !status.Online || status.TimeReliable || status.ObservedSkewMillis > -290000 {
		t.Fatalf("clock drift hidden or confused with offline: %+v", status)
	}
}

func TestNormalizedAccessHashBindsContentAndOrder(t *testing.T) {
	a, b := PayloadChecksum([]byte("grant with expiry A")), PayloadChecksum([]byte("grant with expiry B"))
	x, err := NormalizedAccessHash(map[string]string{"user-b": b, "user-a": a})
	if err != nil {
		t.Fatal(err)
	}
	y, err := NormalizedAccessHash(map[string]string{"user-a": a, "user-b": b})
	if err != nil || len(x) != 64 || x != y {
		t.Fatal("normalization is not deterministic")
	}
	upper, _ := NormalizedAccessHash(map[string]string{"user-a": strings.ToUpper(a), "user-b": strings.ToUpper(b)})
	if upper != x {
		t.Fatal("digest hex casing changed normalized state")
	}
	z, _ := NormalizedAccessHash(map[string]string{"user-a": b, "user-b": b})
	if x == z {
		t.Fatal("access content change lost from digest")
	}
	for _, entries := range []map[string]string{{"": a}, {"user-a": "raw secret"}, {"user-a": strings.Repeat("Z", 64)}} {
		if _, err := NormalizedAccessHash(entries); err == nil {
			t.Fatal("invalid access digest accepted")
		}
	}
}

func TestUnsupportedNegotiationDoesNotApplyOrChangeRevision(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	seedWorking(t, n)
	n.client.SupportedVersions = []int{999}
	ids := h.enqueue(n.id, 1)
	if _, err := n.client.PollOnce(context.Background(), nil); err == nil {
		t.Fatal("incompatible protocol applied a command")
	}
	if n.client.Agent.State().ConfigRevision != "working" || len(n.appliedIDs()) != 0 || h.panel.CommandState(ids[0]) != StateQueued {
		t.Fatal("incompatible peer changed working state")
	}
	status, _ := h.panel.NodeStatus(n.id)
	if status.CompatibilityError == "" {
		t.Fatal("protocol incompatibility reason not visible")
	}
}

func TestCapabilitiesRejectBeforeAllocatingSequence(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	seedWorking(t, n)
	if _, err := n.client.PollOnce(context.Background(), nil); err != nil {
		t.Fatal(err)
	}
	if _, err := h.panel.Enqueue(n.id, "apply_config", json.RawMessage(`{}`)); err == nil {
		t.Fatal("unsupported capability was queued")
	}
	ids := h.enqueue(n.id, 1)
	acks, err := n.client.PollOnce(context.Background(), nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(acks) != 1 || acks[0].Ack.Seq != 1 {
		t.Fatal("capability rejection consumed sequence")
	}
	if _, err := n.client.PollOnce(context.Background(), acks); err != nil {
		t.Fatal(err)
	}
	if !h.allIn(ids, StateApplied)() {
		t.Fatal("supported operation failed after rejection")
	}
}

func postPoll(t *testing.T, n *node, hello Envelope, messages []Envelope) int {
	t.Helper()
	body, _ := json.Marshal(pollRequest{Hello: hello, Acks: messages})
	resp, err := n.client.HTTP.Post(n.client.BaseURL+"/v1/poll", "application/json", bytes.NewReader(body))
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	return resp.StatusCode
}

func TestHeartbeatCannotImpersonateOrRefreshWrongEpoch(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	seedWorking(t, n)
	if _, err := n.client.PollOnce(context.Background(), nil); err != nil {
		t.Fatal(err)
	}
	before, _ := h.panel.NodeStatus(n.id)
	for _, change := range []func(*Envelope){func(e *Envelope) { e.NodeID = "node-b" }, func(e *Envelope) { e.ControlEpoch = 99 }, func(e *Envelope) { e.ProtocolVersion = 999 }} {
		e := Envelope{ProtocolVersion: ProtocolVersion, ControlEpoch: 0, NodeID: n.id, Type: TypeHeartbeat, MessageID: "bad", IssuedAt: time.Now(), Heartbeat: &Heartbeat{}}
		change(&e)
		if code := postPoll(t, n, n.client.hello(), []Envelope{e}); code < 400 {
			t.Fatalf("invalid heartbeat accepted: HTTP %d", code)
		}
		after, _ := h.panel.NodeStatus(n.id)
		if after.Received != before.Received || !after.LastSeen.Equal(before.LastSeen) {
			t.Fatal("invalid heartbeat refreshed liveness")
		}
	}
}

func TestRunStopsOnIncompatibleProtocol(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	n.client.SupportedVersions = []int{999}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	err := n.client.Run(ctx, RunConfig{BackoffBase: time.Millisecond, BackoffMax: time.Millisecond})
	if err == nil || errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("incompatible peer retried indefinitely: %v", err)
	}
}

func TestRevokedStreamCannotReceiveNewCommands(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	n.client.HeartbeatInterval = 15 * time.Millisecond
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	done := make(chan error, 1)
	go func() {
		done <- n.client.Run(ctx, RunConfig{BackoffBase: time.Millisecond, BackoffMax: 10 * time.Millisecond})
	}()
	waitFor(t, "active stream heartbeat", func() bool { s, _ := h.panel.NodeStatus(n.id); return s.Received > 0 })
	h.reg.Revoke(n.id)
	ids := h.enqueue(n.id, 1)
	select {
	case err := <-done:
		if !errors.Is(err, ErrUnauthorized) {
			t.Fatalf("revoked stream did not stop: %v", err)
		}
	case <-ctx.Done():
		t.Fatal("revoked stream kept retrying")
	}
	if len(n.appliedIDs()) != 0 || h.panel.CommandState(ids[0]) != StateQueued {
		t.Fatal("revoked stream received a new command")
	}
}

func TestHeartbeatSkewDoesNotGrowWithSessionAge(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	session := negotiation{ProtocolVersion: ProtocolVersion, ServerTime: time.Now().Add(-10 * time.Minute), receivedAt: time.Now().Add(-10 * time.Minute)}
	heartbeat := n.client.heartbeat(session)
	if !heartbeat.Heartbeat.TimeReliable || heartbeat.Heartbeat.ClockSkewMillis > 1000 || heartbeat.Heartbeat.ClockSkewMillis < -1000 {
		t.Fatal("steady clock became unreliable as session aged")
	}
}

func TestHeartbeatTTLAndReplay(t *testing.T) {
	var advance atomic.Int64
	h := newHarness(t, PanelConfig{HeartbeatTimeout: time.Second, Now: func() time.Time { return time.Now().Add(time.Duration(advance.Load())) }})
	n := h.enroll("node-a")
	seedWorking(t, n)
	if _, err := n.client.PollOnce(context.Background(), nil); err != nil {
		t.Fatal(err)
	}
	before, _ := h.panel.NodeStatus(n.id)
	if !before.Online {
		t.Fatal("valid heartbeat did not make node online")
	}
	advance.Store(int64(2 * time.Second))
	replay := Envelope{ProtocolVersion: ProtocolVersion, ControlEpoch: 0, NodeID: n.id, Type: TypeHeartbeat, MessageID: "replay", IssuedAt: before.IssuedAt,
		Heartbeat: &Heartbeat{ApplyStatus: StateApplied}}
	if code := postPoll(t, n, n.client.hello(), []Envelope{replay}); code != 200 {
		t.Fatal("replay handling failed")
	}
	after, _ := h.panel.NodeStatus(n.id)
	if after.Online || after.Received != before.Received || !after.LastSeen.Equal(before.LastSeen) {
		t.Fatal("replayed heartbeat extended liveness")
	}
}

func TestHeartbeatCanReadApplyingStateWhileHandlerIsBusy(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	seedWorking(t, n)
	started, release := make(chan struct{}), make(chan struct{})
	n.client.Agent.cfg.Handlers["apply_access_delta"] = func(c Command, s *NodeState) error { close(started); <-release; s.AccessStateVersion++; return nil }
	env := Envelope{ProtocolVersion: ProtocolVersion, ControlEpoch: 0, NodeID: n.id, MessageID: "busy", IssuedAt: time.Now(), Type: TypeCommand,
		Command: &Command{CommandID: "busy", Seq: 1, Deadline: time.Now().Add(time.Minute), Kind: "apply_access_delta", Payload: json.RawMessage(`{}`), Checksum: PayloadChecksum([]byte(`{}`))}}
	done := make(chan error, 1)
	go func() { _, err := n.client.Agent.Handle(env); done <- err }()
	<-started
	snapshot := make(chan *Heartbeat, 1)
	go func() {
		snapshot <- n.client.heartbeat(negotiation{ProtocolVersion: ProtocolVersion, ServerTime: time.Now(), receivedAt: time.Now()}).Heartbeat
	}()
	select {
	case state := <-snapshot:
		if state.ApplyStatus != "applying" || state.AccessStateVersion != 17 {
			close(release)
			<-done
			t.Fatal("heartbeat observed uncommitted handler result")
		}
	case <-time.After(time.Second):
		close(release)
		<-done
		t.Fatal("busy handler blocked heartbeat snapshot")
	}
	close(release)
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if n.client.Agent.State().ApplyStatus != StateApplied {
		t.Fatal("application status did not settle")
	}
}
