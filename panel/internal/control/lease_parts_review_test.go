package control

import (
	"errors"
	"fmt"
	"slices"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/leases"
	"github.com/1mishots/mimas/panel/internal/testagent"
)

// Codex review of the chain #28-#33 (2026-12-01): the test agent sent all
// its rights in one lease request, the panel accepts at most
// leases.MaxRequests, and 257 rights got a 400 and no lease. The agent asks
// in parts; the server's limit stays.

func (e *env) leaseExpiries(nodeID string) map[string]time.Time {
	e.t.Helper()
	rows, err := e.pool.Query(testCtx(e.t), `SELECT entitlement_id, expires_at FROM mimas.authorization_leases WHERE node_id = $1`, nodeID)
	if err != nil {
		e.t.Fatal(err)
	}
	defer rows.Close()
	out := map[string]time.Time{}
	for rows.Next() {
		var id string
		var at time.Time
		if err := rows.Scan(&id, &at); err != nil {
			e.t.Fatal(err)
		}
		out[id] = at
	}
	return out
}

func TestLeaseRenewalGoesInPartsOfThePanelsLimit(t *testing.T) {
	e := newEnv(t)
	for i := range leases.MaxRequests {
		e.grant(fmt.Sprintf("part%03d", i), "active", 1)
	}
	for _, n := range []int{leases.MaxRequests, leases.MaxRequests + 1} {
		if n > leases.MaxRequests {
			e.grant("part-extra", "active", 1)
		}
		a := e.agent(fmt.Sprintf("node-%d", n))
		if err := a.Sync(testCtx(t)); err != nil {
			t.Fatal(err)
		}
		denied, err := a.RenewLeases(testCtx(t))
		if err != nil || len(denied) != 0 {
			t.Fatalf("%d rights: %v %v", n, denied, err)
		}
		_, _, set := a.State()
		if len(set) != n || len(e.leaseExpiries(a.NodeID)) != n {
			t.Fatalf("%d rights: %d in the set, %d leases on the panel", n, len(set), len(e.leaseExpiries(a.NodeID)))
		}
		for id := range set {
			if state, _ := a.LeaseState(id); state != testagent.LeaseValid {
				t.Fatalf("%d rights: lease of %s is %s", n, id, state)
			}
		}
	}
}

// A part that fails keeps what the parts before installed; the rights of
// the failed part keep their old leases, neither dropped nor extended; the
// next renewal completes.
func TestAFailedLeasePartKeepsEarlierLeasesAndExtendsNothing(t *testing.T) {
	e := newEnv(t)
	for i := range leases.MaxRequests + 1 {
		e.grant(fmt.Sprintf("part%03d", i), "active", 1)
	}
	a := e.agent("eu-1")
	if err := a.Sync(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	if _, err := a.RenewLeases(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	before := e.leaseExpiries(a.NodeID)
	_, _, set := a.State()
	ids := slices.Sorted(func(yield func(string) bool) {
		for id := range set {
			if !yield(id) {
				return
			}
		}
	})
	last := ids[len(ids)-1] // the second part holds only the last right
	time.Sleep(1100 * time.Millisecond)
	a.FailLeasePart(2)
	if _, err := a.RenewLeases(testCtx(t)); !errors.Is(err, testagent.ErrLeasePartLost) {
		t.Fatalf("renewal with a lost second part: %v", err)
	}
	after := e.leaseExpiries(a.NodeID)
	for _, id := range ids {
		renewed := after[id].After(before[id])
		if id == last && renewed || id != last && !renewed {
			t.Fatalf("right %s (last %v): expires %v, before %v", id, id == last, after[id], before[id])
		}
		if state, _ := a.LeaseState(id); state != testagent.LeaseValid {
			t.Fatalf("lease of %s after a lost part: %s", id, state)
		}
	}
	if _, err := a.RenewLeases(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	if again := e.leaseExpiries(a.NodeID); !again[last].After(before[last]) {
		t.Fatalf("the last right was not renewed on retry: %v, before %v", again[last], before[last])
	}
}
