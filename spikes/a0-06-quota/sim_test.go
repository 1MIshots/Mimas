package quota

import (
	"fmt"
	"math/rand"
	"testing"
	"time"
)

// simConfig describes one randomized scenario. All randomness comes from the
// seed, so any failure is reproducible with `-run TestSimulation/seed=N`.
type simConfig struct {
	seed        int64
	unsafe      bool // restore without reconciliation (to show why it is required)
	ticks       int
	limit       int64
	maxRate     int64 // bytes a user can push per tick
	authTTL     time.Duration
	pLossReport float64
	pLossAck    float64
	pReset      float64
}

type simResult struct {
	served      int64 // ground truth: bytes actually passed by all nodes
	uncounted   int64 // bytes lost from counters by engine restarts (uncertainty)
	leases      int   // budgets granted (each may overshoot by ≤ maxRate)
	restored    bool
	transferred bool
	lostOld     bool
	resumed     bool  // after a restore, grants resumed
	finalFree   int64 // ledger free bytes at the end
	lag         int64 // bytes served beyond grants (enforcement checked once per tick)
	violations  []string
}

type simNode struct {
	n         *Node
	raw       int64
	collected int64 // raw value at last collect
	lost      bool  // permanently unreachable (but may keep serving until its rights end)
}

func runSim(c simConfig) simResult {
	r := rand.New(rand.NewSource(c.seed))
	now := t0
	l := NewLedger(c.limit, Policy{MinGrant: 256 << 10, MaxGrant: 16 * MB, Fraction: 0.25}, "n1")
	ent := Entitlement{Version: 1, Active: true, ValidUntil: t0.Add(365 * 24 * time.Hour)}
	authz := &Authorizer{TTL: c.authTTL, Entitlement: func() Entitlement { return ent }}
	nodes := map[string]*simNode{"n1": {n: NewNode("n1")}, "n2": {n: NewNode("n2")}}
	active := "n1"
	var res simResult
	var snap []byte
	offlineUntil := map[string]int{}
	lastContact := map[string]int{}
	overshoot := map[LeaseID]int64{} // node-local truth: bytes served beyond each lease's grant
	snapTick := 0

	restoreAt := -1
	if r.Float64() < 0.5 {
		restoreAt = c.ticks/3 + r.Intn(c.ticks/3)
	}
	transferAt := -1
	if r.Float64() < 0.5 {
		transferAt = c.ticks/4 + r.Intn(c.ticks/2)
		res.lostOld = r.Float64() < 0.4
	}
	writeOffAt := -1

	online := func(id string, tick int) bool {
		return !nodes[id].lost && tick >= offlineUntil[id]
	}

	for tick := 0; tick < c.ticks; tick++ {
		now = t0.Add(time.Duration(tick) * time.Second)

		// --- control events ---
		if tick%50 == 0 {
			snap, _ = l.Snapshot()
			snapTick = tick
		}
		// Runbook: an unreachable counting node after a restore is declared with a
		// conservative bound: (last contact − backup time + authorization TTL) × max rate.
		if res.restored && !c.unsafe && l.InRecovery() && nodes["n1"].lost && tick > restoreAt+20 {
			window := int64(lastContact["n1"]-snapTick) + int64(c.authTTL/time.Second) + 1
			window = max(window, int64(c.authTTL/time.Second)+1)
			l.DeclareUnreachable("n1", window*c.maxRate, "admin@sim", "n1 lost; bound from last contact, backup time and TTL")
		}
		if tick == restoreAt {
			l, _ = RestoreLedger(snap)
			res.restored = true
			if c.unsafe {
				l.recovery = false // what a naive restore would do
			}
		}
		if tick == transferAt {
			l.BeginTransfer("n2")
			res.transferred = true
			if res.lostOld {
				nodes["n1"].lost = true
				writeOffAt = tick + 30 + r.Intn(60)
			}
		}
		if tick == writeOffAt {
			for _, ls := range l.leases {
				if ls.Node == "n1" && ls.State == LeaseActive {
					l.WriteOff(ls.ID, "admin@sim", "n1 lost during transfer")
				}
			}
		}
		for _, id := range []string{"n1", "n2"} { // fixed order: map iteration is random in Go
			if online(id, tick) && r.Float64() < 0.01 {
				offlineUntil[id] = tick + 1 + r.Intn(int(2*c.authTTL/time.Second))
			}
		}

		for _, id := range []string{"n1", "n2"} {
			sn := nodes[id]

			// --- data plane: serve if allowed (enforcement checked once per tick) ---
			if ok, _ := sn.n.Allowed(now); ok {
				if sn.n.auth != nil && !now.Before(sn.n.auth.Expires) {
					res.violations = append(res.violations, fmt.Sprintf("tick %d: %s served after authorization expiry", tick, id))
				}
				rate := r.Int63n(c.maxRate + 1)
				sn.raw += rate
				res.served += rate
			}
			if r.Float64() < c.pReset { // engine restart: counter starts again
				res.uncounted += sn.raw - sn.collected
				sn.raw, sn.collected = 0, 0
			}
			sn.n.Collect(sn.raw)
			sn.collected = sn.raw
			if ls := sn.n.lease; ls != nil && ls.Used > ls.Granted {
				overshoot[ls.ID] = max(overshoot[ls.ID], ls.Used-ls.Granted)
			}

			if !online(id, tick) {
				continue
			}
			lastContact[id] = tick
			// --- control plane, only while reachable ---
			if l.InRecovery() {
				l.Reconcile(sn.n.Inventory())
				if l.ExitRecovery("admin@sim") != nil {
					continue
				}
			}
			for _, b := range sn.n.Pending() {
				if r.Float64() < c.pLossReport {
					continue
				}
				if l.Report(b) == nil && r.Float64() >= c.pLossAck {
					sn.n.Ack(b.Seq)
				}
			}
			if res.transferred && id == "n1" && l.TransferStatus() != "" {
				if lid, used, ok := sn.n.CloseRequest(); ok {
					if r.Float64() >= c.pLossAck {
						l.Close(lid, used)
					}
				}
			}
			if res.transferred && l.TransferStatus() == "ready" {
				if l.CompleteTransfer() == nil {
					active = "n2"
				}
			}
			if sn.n.AuthWarning(now) {
				if a, err := authz.Renew(id, now, true); err == nil {
					sn.n.InstallAuth(a)
				}
			}
			if id != active {
				continue
			}
			if inv := sn.n.Inventory(); inv.Lease == nil || sn.n.closing || inv.Lease.Used >= inv.Lease.Granted {
				if inv.Lease != nil && !sn.n.closing {
					if lid, used, ok := sn.n.CloseRequest(); ok {
						l.Close(lid, used)
					}
				}
				freeBefore := l.Totals().Free
				if ls, err := l.Grant(id, 4*MB); err == nil {
					if ls.Granted > freeBefore {
						res.violations = append(res.violations, fmt.Sprintf("tick %d: granted %d with only %d free", tick, ls.Granted, freeBefore))
					}
					sn.n.InstallLease(ls)
					res.leases++
					res.resumed = res.resumed || res.restored
				}
			} else if sn.n.NeedsRefill() {
				freeBefore, before := l.Totals().Free, inv.Lease.Granted
				if ls, err := l.Extend(inv.Lease.ID, 4*MB); err == nil {
					if ls.Granted-before > freeBefore {
						res.violations = append(res.violations, fmt.Sprintf("tick %d: extended by %d with only %d free", tick, ls.Granted-before, freeBefore))
					}
					sn.n.InstallLease(ls)
					res.leases++ // an extension is another exhaustion point
					res.resumed = res.resumed || res.restored
				}
			}
		}

		// --- invariants ---
		// (Grant-time checks are above: a conservative write-off may legitimately
		// push confirmed usage over the limit; it then blocks further grants.)
		var lag int64
		for _, b := range overshoot {
			lag += b
		}
		res.lag = lag
		bound := c.limit + lag + res.uncounted
		if res.served > bound {
			res.violations = append(res.violations, fmt.Sprintf("tick %d: served %d > limit+lag+uncounted %d", tick, res.served, bound))
		}
	}
	res.finalFree = l.Totals().Free
	return res
}

// stuck: restored, quota left, but no budget was ever granted again.
func (r simResult) stuck() bool { return r.restored && !r.resumed && r.finalFree >= 16*MB }

func defaultSim(seed int64) simConfig {
	return simConfig{seed: seed, ticks: 3000, limit: 200 * MB, maxRate: 512 << 10, authTTL: 120 * time.Second,
		pLossReport: 0.2, pLossAck: 0.2, pReset: 0.002}
}

// TestSimulation: 400 random scenarios with lost reports and acks, offline
// periods longer than the authorization TTL, engine counter resets, restores
// from an old backup, counting-node transfers and lost nodes.
func TestSimulation(t *testing.T) {
	var restored, transferred, lost int
	var served, limitSum, uncounted, lag int64
	for seed := int64(1); seed <= 400; seed++ {
		c := defaultSim(seed)
		res := runSim(c)
		if len(res.violations) > 0 {
			t.Errorf("seed=%d: %d violations, first: %s", seed, len(res.violations), res.violations[0])
		}
		if res.restored {
			restored++
		}
		if res.transferred {
			transferred++
		}
		if res.lostOld {
			lost++
		}
		if res.stuck() {
			t.Errorf("seed=%d: service did not resume after a reconciled restore (free %d)", seed, res.finalFree)
		}
		served += res.served
		limitSum += c.limit
		uncounted += res.uncounted
		lag += res.lag
	}
	t.Logf("400 scenarios: %d with restore, %d with transfer (%d with the old node lost)", restored, transferred, lost)
	t.Logf("served/limit overall: %.4f; enforcement lag: %.4f%% of limit; bytes lost to counter resets: %.4f%% of served",
		float64(served)/float64(limitSum), 100*float64(lag)/float64(limitSum), 100*float64(uncounted)/float64(served))
}

// TestNaiveRestoreLosesAvailability runs the same scenarios with a restore
// that skips reconciliation. The ledger then believes the node still holds the
// lease from the backup, so the node is starved even though quota is left.
// If this ever finds nothing, the simulation lost its power to detect it.
func TestNaiveRestoreLosesAvailability(t *testing.T) {
	stuck, restored := 0, 0
	for seed := int64(1); seed <= 400; seed++ {
		c := defaultSim(seed)
		c.unsafe = true
		res := runSim(c)
		if res.restored {
			restored++
		}
		if res.stuck() {
			stuck++
		}
	}
	t.Logf("naive restore: %d of %d restored scenarios never got budget again", stuck, restored)
	if stuck == 0 {
		t.Fatal("simulation did not detect the availability failure of a naive restore")
	}
}
