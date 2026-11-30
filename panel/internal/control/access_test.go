package control

import (
	"context"
	"fmt"
	"slices"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"

	"github.com/1mishots/mimas/panel/internal/accessstate"
	"github.com/1mishots/mimas/panel/internal/testagent"
)

// ADR-0020 over the real control endpoint: the test agent pulls the Access
// State by version, applies deltas and snapshots, checks every hash and
// confirms; the panel answers a lost change or a lost state with a
// snapshot, and a version it does not have with reconcile_required.

// grant writes an active right (or changes its state) and updates the
// Access State in the same transaction, as the Entitlement API does.
func (e *env) grant(externalID, state string, version int) string {
	e.t.Helper()
	var id string
	err := pgx.BeginFunc(testCtx(e.t), e.pool, func(tx pgx.Tx) error {
		ctx := testCtx(e.t)
		if _, err := tx.Exec(ctx, `INSERT INTO mimas.users (handle) VALUES ($1) ON CONFLICT (handle) DO NOTHING`, "u-"+externalID); err != nil {
			return err
		}
		if err := tx.QueryRow(ctx, `INSERT INTO mimas.entitlements (user_id, source, integration, external_id, version, state)
			VALUES ((SELECT id FROM mimas.users WHERE handle = $1), 'external', 'shop', $2, $3, $4)
			ON CONFLICT (integration, external_id) DO UPDATE SET version = EXCLUDED.version, state = EXCLUDED.state RETURNING id`,
			"u-"+externalID, externalID, version, state).Scan(&id); err != nil {
			return err
		}
		return accessstate.Changed(ctx, tx, id)
	})
	if err != nil {
		e.t.Fatal(err)
	}
	return id
}

func (e *env) agent(name string) *testagent.Agent {
	e.t.Helper()
	id := e.node(name)
	token, _, err := e.store.IssueEnrollmentToken(testCtx(e.t), id, time.Hour)
	if err != nil {
		e.t.Fatal(err)
	}
	a, err := testagent.Enroll(testCtx(e.t), e.addr, e.ca.Pool(), token)
	if err != nil {
		e.t.Fatal(err)
	}
	if err := a.Hello(testCtx(e.t)); err != nil {
		e.t.Fatal(err)
	}
	return a
}

// inSync checks that the agent holds exactly want at the panel's version and
// that the panel recorded the agent's confirmation.
func (e *env) inSync(a *testagent.Agent, want ...string) {
	e.t.Helper()
	seq, hash, set := a.State()
	status, err := accessstate.New(e.pool).Status(testCtx(e.t), a.NodeID, "", 1000)
	if err != nil || len(status) != 1 {
		e.t.Fatalf("status: %v %v", status, err)
	}
	st := status[0]
	if st.Seq != seq || st.Hash != hash || st.AppliedSeq != seq || set.Hash() != hash || len(set) != len(want) {
		e.t.Fatalf("agent at %d %s with %d rights; panel %+v", seq, hash, len(set), st)
	}
	for _, id := range want {
		if _, ok := set[id]; !ok {
			e.t.Fatalf("right %s missing on the agent", id)
		}
	}
}

func TestTheAgentFollowsTheAccessStateByVersion(t *testing.T) {
	e := newEnv(t)
	alice := e.grant("alice", "active", 1)
	a := e.agent("eu-1")
	if err := a.Sync(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	e.inSync(a, alice)
	bob := e.grant("bob", "active", 1)
	e.grant("alice", "active", 2)
	if err := a.Sync(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	e.inSync(a, alice, bob)
	if got := a.Modes(); !slices.Equal(got, []string{"snapshot", "current", "deltas", "current"}) {
		t.Fatalf("modes: %v", got)
	}
	if _, _, set := a.State(); set[alice].Version != 2 {
		t.Fatalf("alice's right at version %d", set[alice].Version)
	}
	if refused := a.Refusals(); len(refused) != 0 {
		t.Fatalf("refused confirmations: %v", refused)
	}
}

// A change lost on the node shows in the hash; the panel answers that
// version and hash with a snapshot. A restart without state gets one too.
func TestALostChangeAndALostStateAreRepairedBySnapshot(t *testing.T) {
	e := newEnv(t)
	a := e.agent("eu-1")
	if err := a.Sync(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	alice := e.grant("alice", "active", 1)
	a.GarbleNextDelta()
	if err := a.Sync(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	e.inSync(a, alice)
	modes := a.Modes()
	if !slices.Equal(modes[len(modes)-3:], []string{"deltas", "snapshot", "current"}) {
		t.Fatalf("after a lost change: %v", modes)
	}
	// The garbled version was never recorded as applied.
	if refused := a.Refusals(); len(refused) != 1 || refused[0] != "409 hash_mismatch" {
		t.Fatalf("refusals: %v", refused)
	}
	bob := e.grant("bob", "active", 1)
	a.LoseState()
	if err := a.Sync(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	e.inSync(a, alice, bob)
	modes = a.Modes()
	if !slices.Equal(modes[len(modes)-2:], []string{"snapshot", "current"}) {
		t.Fatalf("after a lost state: %v", modes)
	}
}

func TestAccessSyncRefusesWhatDoesNotFit(t *testing.T) {
	e := newEnv(t)
	id, cert := e.streamingNode("eu-1")
	c := e.client(&cert, 0)
	if status, out := e.post(c, "/v1/access/pull", map[string]any{"engine_instance": "xray", "seq": 5, "hash": fmt.Sprintf("%064d", 0)}); status != 409 || out["error"] != "reconcile_required" {
		t.Fatalf("ahead of the panel: %d %v", status, out)
	}
	status, snap := e.post(c, "/v1/access/pull", map[string]any{"engine_instance": "xray", "seq": 0})
	if status != 200 || snap["mode"] != "snapshot" || snap["seq"].(float64) != 1 {
		t.Fatalf("snapshot: %d %v", status, snap)
	}
	if status, out := e.post(c, "/v1/access/applied", map[string]any{"engine_instance": "xray", "seq": 1, "hash": fmt.Sprintf("%064d", 0)}); status != 409 || out["status"] != "hash_mismatch" {
		t.Fatalf("wrong hash: %d %v", status, out)
	}
	if status, out := e.post(c, "/v1/access/applied", map[string]any{"engine_instance": "xray", "seq": 1, "hash": snap["hash"]}); status != 200 || out["status"] != "recorded" {
		t.Fatalf("confirmation: %d %v", status, out)
	}
	for _, bad := range []map[string]any{
		{"engine_instance": "xray", "seq": -1},
		{"engine_instance": "Xray!", "seq": 0},
		{"engine_instance": "xray", "seq": 1, "hash": "abc"},
		{"engine_instance": "xray", "seq": 0, "unknown": true},
	} {
		if status, _ := e.post(c, "/v1/access/pull", bad); status != 400 {
			t.Fatalf("pull %v: %d", bad, status)
		}
	}
	if status, _ := e.post(c, "/v1/access/pull", map[string]any{"engine_instance": "other", "seq": 0}); status != 404 {
		t.Fatalf("unknown instance: %d", status)
	}
	other, _ := e.streamingNode("eu-2")
	if status, _ := e.post(c, "/v1/access/pull", map[string]any{"node_id": other, "engine_instance": "xray", "seq": 0}); status != 403 {
		t.Fatalf("another node's state: %d", status)
	}
	_ = id
}

// The stream announces a new version; the agent pulls it at once.
func TestTheStreamAnnouncesANewVersion(t *testing.T) {
	e := newEnvTiming(t, fastTiming)
	a := e.agent("eu-1")
	ctx, cancel := context.WithCancel(testCtx(t))
	done := make(chan error, 1)
	go func() { _, err := a.Stream(ctx, 200*time.Millisecond); done <- err }()
	defer func() { cancel(); <-done }()
	alice := e.grant("alice", "active", 1)
	deadline := time.Now().Add(5 * time.Second)
	for {
		if _, _, set := a.State(); len(set) == 1 {
			if _, ok := set[alice]; ok {
				break
			}
		}
		if time.Now().After(deadline) {
			t.Fatalf("the stream did not bring the new version; modes %v", a.Modes())
		}
		time.Sleep(20 * time.Millisecond)
	}
	// Only the announcement triggered pulls: the agent never polls on its own.
	if len(a.Modes()) == 0 {
		t.Fatal("no pull")
	}
}
