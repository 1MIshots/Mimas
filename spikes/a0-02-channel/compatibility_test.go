package channel

import (
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"sync/atomic"
	"testing"
	"time"

	legacy "github.com/1mishots/mimas/spikes/a0-02-channel/testdata/legacyv1"
)

func TestFrozenV1SourcesUnchanged(t *testing.T) {
	var manifest struct {
		Commit string
		Files  map[string]string
	}
	data, err := os.ReadFile("testdata/legacyv1/manifest.json")
	if err != nil {
		t.Fatal(err)
	}
	if err = json.Unmarshal(data, &manifest); err != nil {
		t.Fatal(err)
	}
	if manifest.Commit != "89cf0cc404040883f43e3c55a4fff203887739c0" || len(manifest.Files) != 6 {
		t.Fatal("legacy fixture source changed")
	}
	for name, want := range manifest.Files {
		if filepath.Base(name) != name {
			t.Fatal("invalid fixture path")
		}
		data, err := os.ReadFile(filepath.Join("testdata/legacyv1", name))
		if err != nil {
			t.Fatal(err)
		}
		sum := sha256.Sum256(data)
		if hex.EncodeToString(sum[:]) != want {
			t.Fatalf("frozen v1 source changed: %s", name)
		}
	}
}

func TestPanelNWithUnmodifiedPreviousNode(t *testing.T) {
	for _, stream := range []bool{true, false} {
		t.Run(map[bool]string{true: "stream", false: "polling"}[stream], func(t *testing.T) {
			h := newHarness(t, PanelConfig{})
			if err := h.reg.CreateNode("legacy-node"); err != nil {
				t.Fatal(err)
			}
			token, err := h.reg.IssueToken("legacy-node", time.Minute)
			if err != nil {
				t.Fatal(err)
			}
			cert, pool, err := legacy.EnrollNode(context.Background(), h.url, "panel.test", token, h.ca.Fingerprint())
			if err != nil {
				t.Fatal(err)
			}
			pub, _, err := ed25519.GenerateKey(rand.Reader)
			if err != nil {
				t.Fatal(err)
			}
			store := &legacy.MemStore{}
			if err := store.Save(legacy.NodeState{ConfigRevision: "working"}); err != nil {
				t.Fatal(err)
			}
			var executions atomic.Int32
			agent, err := legacy.NewAgent(legacy.AgentConfig{NodeID: "legacy-node", Store: store, RecoveryPub: pub, MaxSkew: time.Minute,
				Handlers: map[string]legacy.Handler{"apply_access_delta": func(c legacy.Command, s *legacy.NodeState) error {
					executions.Add(1)
					s.AccessStateVersion++
					return nil
				}}})
			if err != nil {
				t.Fatal(err)
			}
			client := &legacy.NodeClient{BaseURL: h.url, HTTP: legacy.ControlHTTPClient(cert, pool, "panel.test"), NodeID: "legacy-node", Agent: agent}
			ids := h.enqueue("legacy-node", 2)
			ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
			defer cancel()
			if stream {
				done := make(chan error, 1)
				client.DropAck = func(legacy.Ack) bool { return true }
				if err := client.Stream(ctx); err == nil {
					t.Fatal("legacy ACK-loss phase did not interrupt stream")
				}
				client.DropAck = nil
				// Restart the actual old Agent from its persisted store before redelivery.
				client.Agent, err = legacy.NewAgent(legacy.AgentConfig{NodeID: "legacy-node", Store: store, RecoveryPub: pub, MaxSkew: time.Minute,
					Handlers: map[string]legacy.Handler{"apply_access_delta": func(c legacy.Command, s *legacy.NodeState) error {
						executions.Add(1)
						s.AccessStateVersion++
						return nil
					}}})
				if err != nil {
					t.Fatal(err)
				}
				go func() { done <- client.Stream(ctx) }()
				waitFor(t, "old node acknowledged redelivery", h.allIn(ids, StateApplied))
				cancel()
				<-done
			} else {
				acks, err := client.PollOnce(ctx, nil)
				if err != nil {
					t.Fatal(err)
				}
				acks, err = client.PollOnce(ctx, nil) // ACK loss, old implementation must deduplicate
				if err != nil {
					t.Fatal(err)
				}
				if _, err = client.PollOnce(ctx, acks); err != nil {
					t.Fatal(err)
				}
			}
			if !h.allIn(ids, StateApplied)() || executions.Load() != 2 || client.Agent.State().ConfigRevision != "working" {
				t.Fatal("previous node lost ordering, idempotence, or active revision")
			}
			status, _ := h.panel.NodeStatus("legacy-node")
			if status.ProtocolVersion != PreviousProtocolVersion || status.Online || !status.LastSeen.IsZero() {
				t.Fatalf("legacy Hello incorrectly claimed heartbeat: %+v", status)
			}
			if _, err = h.panel.Enqueue("legacy-node", "apply_config", json.RawMessage(`{}`)); !errors.Is(err, ErrIncompatible) {
				t.Fatal("unsupported operation queued for old node")
			}
		})
	}
}

func TestHighestMutualVersionIsUsedOnBothTransports(t *testing.T) {
	for _, panelVersions := range [][]int{{2, 1}, {1}} {
		h := newHarness(t, PanelConfig{SupportedVersions: panelVersions})
		n := h.enroll("node-a")
		ids := h.enqueue(n.id, 1)
		acks, err := n.client.PollOnce(context.Background(), nil)
		if err != nil {
			t.Fatal(err)
		}
		if len(acks) != 1 || acks[0].ProtocolVersion != panelVersions[0] {
			t.Fatal("reply changed negotiated version")
		}
		if _, err = n.client.PollOnce(context.Background(), acks); err != nil {
			t.Fatal(err)
		}
		if !h.allIn(ids, StateApplied)() {
			t.Fatal("negotiated polling failed")
		}
		more := h.enqueue(n.id, 1)
		ctx, cancel := context.WithTimeout(context.Background(), time.Second)
		done := make(chan error, 1)
		go func() { done <- n.client.Stream(ctx) }()
		waitFor(t, "negotiated stream", h.allIn(more, StateApplied))
		cancel()
		<-done
		status, _ := h.panel.NodeStatus(n.id)
		if status.ProtocolVersion != panelVersions[0] {
			t.Fatal("highest mutual protocol not selected")
		}
	}
}

func TestPendingUnsupportedCommandDoesNotReachNode(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	seedWorking(t, n)
	id, err := h.panel.Enqueue(n.id, "apply_config", json.RawMessage(`{}`)) // queued before first Hello
	if err != nil {
		t.Fatal(err)
	}
	if _, err = n.client.PollOnce(context.Background(), nil); !errors.Is(err, ErrIncompatible) {
		t.Fatalf("pending capability mismatch: %v", err)
	}
	if h.panel.CommandState(id) != StateQueued || n.client.Agent.State().ConfigRevision != "working" || len(n.appliedIDs()) != 0 {
		t.Fatal("unsupported pending command changed active revision")
	}
	status, _ := h.panel.NodeStatus(n.id)
	if status.CompatibilityError == "" {
		t.Fatal("incompatibility reason not visible")
	}
}
