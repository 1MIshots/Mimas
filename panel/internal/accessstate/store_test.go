package accessstate

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"sync"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/access"
	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/schema"
)

// ADR-0011, ADR-0020, MIM-CFG-004: a version and a hash per engine instance,
// a delta per change, a snapshot when the node's version or hash does not
// fit, and a confirmation recorded only with the panel's hash.

func testCtx(t *testing.T) context.Context {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	t.Cleanup(cancel)
	return ctx
}

func fixture(t *testing.T) (*Store, *pgxpool.Pool) {
	t.Helper()
	database := dbtest.Fresh(t)
	if _, err := schema.Migrate(testCtx(t), database.OwnerURL); err != nil {
		t.Fatal(err)
	}
	pool, err := db.Open(testCtx(t), database.AppURL)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(pool.Close)
	return New(pool), pool
}

func newNode(t *testing.T, pool *pgxpool.Pool, name string) string {
	t.Helper()
	var id string
	if err := pool.QueryRow(testCtx(t), `INSERT INTO mimas.nodes (name) VALUES ($1) RETURNING id`, name).Scan(&id); err != nil {
		t.Fatal(err)
	}
	return id
}

// right writes an entitlement the way the Entitlement API does (state,
// version) and runs Changed in the same transaction.
func right(t *testing.T, pool *pgxpool.Pool, externalID, state string, version int64) string {
	t.Helper()
	var id string
	err := pgx.BeginFunc(testCtx(t), pool, func(tx pgx.Tx) error {
		if _, err := tx.Exec(testCtx(t), `INSERT INTO mimas.users (handle) VALUES ($1) ON CONFLICT (handle) DO NOTHING`, "u-"+externalID); err != nil {
			return err
		}
		err := tx.QueryRow(testCtx(t), `INSERT INTO mimas.entitlements (user_id, source, integration, external_id, version, state)
			VALUES ((SELECT id FROM mimas.users WHERE handle = $1), 'external', 'shop', $2, $3, $4)
			ON CONFLICT (integration, external_id) DO UPDATE SET version = EXCLUDED.version, state = EXCLUDED.state
			RETURNING id`, "u-"+externalID, externalID, version, state).Scan(&id)
		if err != nil {
			return err
		}
		return Changed(testCtx(t), tx, id)
	})
	if err != nil {
		t.Fatal(err)
	}
	return id
}

// snapshotSet pulls a snapshot and checks that its hash is the hash of its
// entries.
func snapshotSet(t *testing.T, s *Store, nodeID string) (Reply, access.Set) {
	t.Helper()
	r, err := s.Pull(testCtx(t), nil, nodeID, InstanceName, 0, "")
	if err != nil || r.Mode != ModeSnapshot {
		t.Fatalf("snapshot: %+v %v", r, err)
	}
	var entries []access.Entry
	for _, raw := range r.Entries {
		var e access.Entry
		if err := json.Unmarshal(raw, &e); err != nil {
			t.Fatal(err)
		}
		entries = append(entries, e)
	}
	set, err := access.FromEntries(entries)
	if err != nil {
		t.Fatal(err)
	}
	if set.Hash() != r.Hash {
		t.Fatalf("snapshot hash %s, entries hash %s", r.Hash, set.Hash())
	}
	return r, set
}

func TestANewInstanceHoldsEveryActiveRight(t *testing.T) {
	s, pool := fixture(t)
	a := right(t, pool, "a", "active", 1)
	right(t, pool, "b", "suspended", 1)
	right(t, pool, "c", "revoked", 1)
	n := newNode(t, pool, "eu-1")
	if _, err := s.Pull(testCtx(t), nil, n, InstanceName, 0, ""); !errors.Is(err, ErrNotFound) {
		t.Fatalf("pull before the instance exists: %v", err)
	}
	if err := s.Ensure(testCtx(t), nil, n); err != nil {
		t.Fatal(err)
	}
	if err := s.Ensure(testCtx(t), nil, n); err != nil { // a second hello changes nothing
		t.Fatal(err)
	}
	r, set := snapshotSet(t, s, n)
	if r.Seq != 1 || len(set) != 1 || set[a].Version != 1 {
		t.Fatalf("new instance: seq %d set %v", r.Seq, set)
	}
}

func TestEveryChangeIsOneVersionWithOneDelta(t *testing.T) {
	s, pool := fixture(t)
	n := newNode(t, pool, "eu-1")
	if err := s.Ensure(testCtx(t), nil, n); err != nil {
		t.Fatal(err)
	}
	empty, _ := snapshotSet(t, s, n)
	a := right(t, pool, "a", "active", 1)
	right(t, pool, "a", "active", 2)
	right(t, pool, "a", "active", 2)    // the same entry again: no version
	right(t, pool, "b", "suspended", 1) // never in the set: no version
	right(t, pool, "a", "revoked", 3)
	right(t, pool, "a", "revoked", 4) // still out: no version
	r, err := s.Pull(testCtx(t), nil, n, InstanceName, empty.Seq, empty.Hash)
	if err != nil || r.Mode != ModeDeltas || r.Seq != 4 || len(r.Deltas) != 3 {
		t.Fatalf("deltas: %+v %v", r, err)
	}
	set := access.Set{}
	wantOps := []string{access.OpPut, access.OpPut, access.OpRemove}
	for i, d := range r.Deltas {
		var ops []access.Op
		if err := json.Unmarshal(d.Ops, &ops); err != nil {
			t.Fatal(err)
		}
		if d.Seq != int64(i+2) || len(ops) != 1 || ops[0].Op != wantOps[i] {
			t.Fatalf("delta %d: %+v", i, d)
		}
		next, err := set.Apply(ops)
		if err != nil {
			t.Fatal(err)
		}
		if next.Hash() != d.Hash {
			t.Fatalf("delta %d hash %s, applied %s", d.Seq, d.Hash, next.Hash())
		}
		set = next
	}
	if _, ok := set[a]; ok || set.Hash() != r.Hash {
		t.Fatalf("after revocation: %v", set)
	}
	if r, err := s.Pull(testCtx(t), nil, n, InstanceName, 4, set.Hash()); err != nil || r.Mode != ModeCurrent {
		t.Fatalf("current: %+v %v", r, err)
	}
}

func TestAVersionThatDoesNotFitGetsASnapshot(t *testing.T) {
	s, pool := fixture(t)
	n := newNode(t, pool, "eu-1")
	if err := s.Ensure(testCtx(t), nil, n); err != nil {
		t.Fatal(err)
	}
	v1, _ := snapshotSet(t, s, n)
	for i := range 5 {
		right(t, pool, fmt.Sprint("r", i), "active", 1)
	}
	// The right version with a wrong hash: the node's set differs.
	wrong := access.Set{}.Hash()
	if r, err := s.Pull(testCtx(t), nil, n, InstanceName, 3, wrong); err != nil || r.Mode != ModeSnapshot || r.Seq != 6 {
		t.Fatalf("wrong hash: %+v %v", r, err)
	}
	// Older than the kept deltas.
	old := KeepDeltas
	KeepDeltas = 2
	t.Cleanup(func() { KeepDeltas = old })
	right(t, pool, "r-last", "active", 1)
	if r, err := s.Pull(testCtx(t), nil, n, InstanceName, v1.Seq, v1.Hash); err != nil || r.Mode != ModeSnapshot {
		t.Fatalf("older than the kept deltas: %+v %v", r, err)
	}
	var deltas int
	if err := pool.QueryRow(testCtx(t), `SELECT count(*) FROM mimas.access_deltas`).Scan(&deltas); err != nil || deltas != 2 {
		t.Fatalf("kept deltas: %d %v", deltas, err)
	}
	// The kept base still answers with deltas.
	var base int64
	var baseHash string
	if err := pool.QueryRow(testCtx(t), `SELECT base_seq, base_hash FROM mimas.access_states`).Scan(&base, &baseHash); err != nil {
		t.Fatal(err)
	}
	if r, err := s.Pull(testCtx(t), nil, n, InstanceName, base, baseHash); err != nil || r.Mode != ModeDeltas || len(r.Deltas) != 2 {
		t.Fatalf("from the base: %+v %v", r, err)
	}
	// Ahead of the panel: nothing is handed out.
	if _, err := s.Pull(testCtx(t), nil, n, InstanceName, 99, wrong); !errors.Is(err, ErrReconcile) {
		t.Fatalf("ahead of the panel: %v", err)
	}
	for _, bad := range []struct {
		seq  int64
		hash string
	}{{-1, ""}, {0, wrong}, {1, ""}, {1, "ABC"}} {
		if _, err := s.Pull(testCtx(t), nil, n, InstanceName, bad.seq, bad.hash); !errors.Is(err, ErrInvalid) {
			t.Fatalf("pull %d %q: %v", bad.seq, bad.hash, err)
		}
	}
}

func TestAConfirmationIsRecordedOnlyWithThePanelsHash(t *testing.T) {
	s, pool := fixture(t)
	n := newNode(t, pool, "eu-1")
	if err := s.Ensure(testCtx(t), nil, n); err != nil {
		t.Fatal(err)
	}
	right(t, pool, "a", "active", 1)
	r, _ := snapshotSet(t, s, n)
	applied := func() (int64, *string) {
		var seq int64
		var hash *string
		if err := pool.QueryRow(testCtx(t), `SELECT applied_seq, applied_hash FROM mimas.access_states`).Scan(&seq, &hash); err != nil {
			t.Fatal(err)
		}
		return seq, hash
	}
	if err := s.Applied(testCtx(t), nil, n, InstanceName, r.Seq, access.Set{}.Hash()); !errors.Is(err, ErrHashMismatch) {
		t.Fatalf("wrong hash: %v", err)
	}
	if seq, _ := applied(); seq != 0 {
		t.Fatalf("a wrong hash was recorded: %d", seq)
	}
	if err := s.Applied(testCtx(t), nil, n, InstanceName, r.Seq, r.Hash); err != nil {
		t.Fatal(err)
	}
	if seq, hash := applied(); seq != r.Seq || hash == nil || *hash != r.Hash {
		t.Fatalf("recorded: %d %v", seq, hash)
	}
	// An older confirmation does not move it back.
	var v1 string
	if err := pool.QueryRow(testCtx(t), `SELECT base_hash FROM mimas.access_states`).Scan(&v1); err != nil {
		t.Fatal(err)
	}
	if err := s.Applied(testCtx(t), nil, n, InstanceName, 1, v1); err != nil {
		t.Fatal(err)
	}
	if seq, _ := applied(); seq != r.Seq {
		t.Fatalf("moved back to %d", seq)
	}
	if err := s.Applied(testCtx(t), nil, n, InstanceName, r.Seq+1, r.Hash); !errors.Is(err, ErrReconcile) {
		t.Fatalf("ahead: %v", err)
	}
}

// Parallel changes of many rights: versions without gaps, one delta each,
// the final hash equal to the hash of the final set (the instance rows are
// locked in one order, no change is lost).
func TestParallelChangesAreSerializedPerInstance(t *testing.T) {
	s, pool := fixture(t)
	nodes := []string{newNode(t, pool, "eu-1"), newNode(t, pool, "eu-2")}
	for _, n := range nodes {
		if err := s.Ensure(testCtx(t), nil, n); err != nil {
			t.Fatal(err)
		}
	}
	const rights = 24
	var wg sync.WaitGroup
	for i := range rights {
		wg.Add(1)
		go func() {
			defer wg.Done()
			right(t, pool, fmt.Sprint("p", i), "active", 1)
		}()
	}
	wg.Wait()
	for _, n := range nodes {
		r, set := snapshotSet(t, s, n)
		if r.Seq != rights+1 || len(set) != rights {
			t.Fatalf("node %s: seq %d, %d rights", n, r.Seq, len(set))
		}
		var seqs []int64
		rows, _ := pool.Query(testCtx(t), `SELECT d.seq FROM mimas.access_deltas d JOIN mimas.engine_instances i ON i.id = d.engine_instance_id
			WHERE i.node_id = $1 ORDER BY d.seq`, n)
		seqs, err := pgx.CollectRows(rows, pgx.RowTo[int64])
		if err != nil || len(seqs) != rights || seqs[0] != 2 || seqs[rights-1] != rights+1 {
			t.Fatalf("deltas: %v %v", seqs, err)
		}
	}
}
