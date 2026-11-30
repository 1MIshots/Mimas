package entitlements

import (
	"context"
	"encoding/json"
	"sync"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/access"
	"github.com/1mishots/mimas/panel/internal/accessstate"
)

// ADR-0020: a right changes the Access State of every engine instance in
// its own transaction; an instance created while a change is in flight
// still gets it (the change holds the instances lock shared, the creation
// exclusively).

func snapshot(t *testing.T, a *accessstate.Store, nodeID string) access.Set {
	t.Helper()
	r, err := a.Pull(testCtx(t), nil, nodeID, accessstate.InstanceName, 0, "")
	if err != nil {
		t.Fatal(err)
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
	if err != nil || set.Hash() != r.Hash {
		t.Fatalf("snapshot: %v, hash %s vs %s", err, r.Hash, set.Hash())
	}
	return set
}

func TestARightChangesTheAccessStateOfEveryInstance(t *testing.T) {
	s, pool := fixture(t)
	a := accessstate.New(pool)
	var nodeID string
	if err := pool.QueryRow(testCtx(t), `INSERT INTO mimas.nodes (name) VALUES ('eu-1') RETURNING id`).Scan(&nodeID); err != nil {
		t.Fatal(err)
	}
	if err := a.Ensure(testCtx(t), nil, nodeID); err != nil {
		t.Fatal(err)
	}
	res, err := s.Apply(testCtx(t), event("e1", 1, StateActive))
	if err != nil {
		t.Fatal(err)
	}
	if set := snapshot(t, a, nodeID); len(set) != 1 || set[res.Current.ID].Version != 1 {
		t.Fatalf("after grant: %v", set)
	}
	// A stale event changes nothing, a revocation takes the right out.
	if _, err := s.Apply(testCtx(t), event("e0", 1, StateRevoked)); err != nil {
		t.Fatal(err)
	}
	if set := snapshot(t, a, nodeID); len(set) != 1 {
		t.Fatalf("a stale revocation changed the set: %v", set)
	}
	if _, err := s.Apply(testCtx(t), event("e2", 2, StateRevoked)); err != nil {
		t.Fatal(err)
	}
	if set := snapshot(t, a, nodeID); len(set) != 0 {
		t.Fatalf("after revocation: %v", set)
	}
}

func TestAnInstanceCreatedDuringAChangeStillGetsIt(t *testing.T) {
	s, pool := fixture(t)
	a := accessstate.New(pool)
	var nodeID string
	if err := pool.QueryRow(testCtx(t), `INSERT INTO mimas.nodes (name) VALUES ('eu-1') RETURNING id`).Scan(&nodeID); err != nil {
		t.Fatal(err)
	}
	held, release := make(chan struct{}), make(chan struct{})
	var once sync.Once
	s.pause = func(ev Event, at string) {
		if at == "written" {
			once.Do(func() { close(held) })
			<-release
		}
	}
	applied := make(chan error, 1)
	go func() {
		_, err := s.Apply(context.Background(), event("e1", 1, StateActive))
		applied <- err
	}()
	<-held // the change is written and not committed; no instance existed for it
	ensured := make(chan error, 1)
	go func() { ensured <- a.Ensure(context.Background(), nil, nodeID) }()
	select {
	case err := <-ensured:
		close(release)
		<-applied
		t.Fatalf("the instance was created while a change was in flight: %v", err)
	case <-time.After(500 * time.Millisecond):
	}
	close(release)
	if err := <-applied; err != nil {
		t.Fatal(err)
	}
	if err := <-ensured; err != nil {
		t.Fatal(err)
	}
	if set := snapshot(t, a, nodeID); len(set) != 1 {
		t.Fatalf("the change in flight is missing from the new instance: %v", set)
	}
}
