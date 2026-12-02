package control

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/accessstate"
	"github.com/1mishots/mimas/panel/internal/commands"
)

// Codex review of PR #26 (2026-11-30): a node's request must not change
// anything after the revocation of its certificate has committed. The
// request below passes the per-request check while the revocation is still
// uncommitted; the change itself then waits for the certificate row and is
// refused once the revocation commits.
func TestARequestRacingARevocationChangesNothing(t *testing.T) {
	cases := []struct {
		name, path string
		body       func(c commands.Command, hash string) map[string]any
	}{
		{"hello", "/v1/hello", func(commands.Command, string) map[string]any {
			return map[string]any{"control_epoch": 1, "protocol_versions": []int{1}, "agent_version": "0.2.0", "command_kinds": []string{"ping"}}
		}},
		{"heartbeat", "/v1/heartbeat", func(commands.Command, string) map[string]any {
			return map[string]any{"protocol_version": 1, "agent_version": "0.2.0"}
		}},
		{"poll", "/v1/commands/poll", func(commands.Command, string) map[string]any { return map[string]any{} }},
		{"ack", "/v1/commands/ack", func(c commands.Command, _ string) map[string]any {
			return map[string]any{"acks": []map[string]any{{"command_id": c.ID, "seq": c.Seq, "state": "applied"}}}
		}},
		{"leases", "/v1/leases", func(commands.Command, string) map[string]any {
			return map[string]any{"engine_instance": "xray", "rights": []any{}}
		}},
		{"usage", "/v1/usage", func(commands.Command, string) map[string]any {
			return map[string]any{"batches": []any{}}
		}},
		{"access pull", "/v1/access/pull", func(commands.Command, string) map[string]any {
			return map[string]any{"engine_instance": "xray", "seq": 0}
		}},
		{"access applied", "/v1/access/applied", func(_ commands.Command, hash string) map[string]any {
			return map[string]any{"engine_instance": "xray", "seq": 1, "hash": hash}
		}},
	}
	e := newEnv(t)
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			id, cert := e.streamingNode("race-" + strings.ReplaceAll(tc.name, " ", "-"))
			delivered := e.queue(id, 1)
			if _, _, err := e.cmds.Poll(testCtx(t), id); err != nil {
				t.Fatal(err)
			}
			queued := e.queue(id, 2)
			target := delivered
			snap, err := accessstate.New(e.pool).Pull(testCtx(t), nil, id, accessstate.InstanceName, 0, "")
			if err != nil {
				t.Fatal(err)
			}
			client := e.client(&cert, 0)

			revoke, err := e.pool.Begin(testCtx(t))
			if err != nil {
				t.Fatal(err)
			}
			defer revoke.Rollback(context.Background())
			if _, err := revoke.Exec(testCtx(t), `UPDATE mimas.node_certificates SET revoked_at = now() WHERE node_id = $1 AND revoked_at IS NULL`, id); err != nil {
				t.Fatal(err)
			}
			status := make(chan int, 1)
			go func() { code, _ := e.post(client, tc.path, tc.body(target, snap.Hash)); status <- code }()
			deadline := time.Now().Add(3 * time.Second)
			for waiting := false; !waiting; {
				select {
				case code := <-status:
					t.Fatalf("%s answered %d while the revocation was in progress", tc.path, code)
				default:
				}
				if err := e.pool.QueryRow(testCtx(t), `SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE datname = current_database()
					AND wait_event_type = 'Lock' AND query LIKE '%node_certificates%')`).Scan(&waiting); err != nil {
					t.Fatal(err)
				}
				if time.Now().After(deadline) {
					t.Fatalf("%s did not wait for the certificate row", tc.path)
				}
				time.Sleep(10 * time.Millisecond)
			}
			if err := revoke.Commit(testCtx(t)); err != nil {
				t.Fatal(err)
			}
			if code := <-status; code != 401 {
				t.Fatalf("%s after the revocation committed: %d, want 401", tc.path, code)
			}
			stored, err := e.cmds.List(testCtx(t), id, 0, 1000)
			if err != nil || len(stored) != 2 {
				t.Fatalf("commands: %v %d", err, len(stored))
			}
			if stored[0].ID != delivered.ID || stored[0].State != commands.StateDelivered ||
				stored[1].ID != queued.ID || stored[1].State != commands.StateQueued {
				t.Fatalf("a refused request changed the queue: %+v", stored)
			}
			var agent string
			var applied int64
			if err := e.pool.QueryRow(testCtx(t), `SELECT coalesce(n.agent_version, ''), s.applied_seq FROM mimas.nodes n
				JOIN mimas.engine_instances i ON i.node_id = n.id JOIN mimas.access_states s ON s.engine_instance_id = i.id
				WHERE n.id = $1`, id).Scan(&agent, &applied); err != nil {
				t.Fatal(err)
			}
			if applied != 0 {
				t.Fatalf("a refused request recorded access version %d as applied", applied)
			}
			if agent != "0.1.0" {
				t.Fatalf("a refused request recorded agent version %q", agent)
			}
		})
	}
}

// A heartbeat on an open stream after the revocation committed: refused in
// its own transaction, the stream closes, nothing is recorded. The long tick
// keeps the periodic check out of the way.
func TestStreamHeartbeatAfterRevocationIsRefused(t *testing.T) {
	e := newEnvTiming(t, Timing{StreamTick: time.Hour, StreamSilence: time.Hour})
	id, cert := e.streamingNode("revoked-heartbeat")
	s := e.openStream(&cert)
	if err := e.store.RevokeCertificate(testCtx(t), id); err != nil {
		t.Fatal(err)
	}
	s.send(map[string]any{"type": "heartbeat", "nonce": "late", "agent_version": "0.2.0", "protocol_version": 1})
	if reason := s.ended(3 * time.Second); reason != "unauthorized" {
		t.Fatalf("close reason %q", reason)
	}
	var agent string
	if err := e.pool.QueryRow(testCtx(t), `SELECT coalesce(agent_version, '') FROM mimas.nodes WHERE id = $1`, id).Scan(&agent); err != nil {
		t.Fatal(err)
	}
	if agent != "0.1.0" {
		t.Fatalf("a refused heartbeat recorded agent version %q", agent)
	}
}
