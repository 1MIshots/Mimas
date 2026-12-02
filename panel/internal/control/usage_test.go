package control

import (
	"errors"
	"fmt"
	"math/rand/v2"
	"slices"
	"testing"

	"github.com/1mishots/mimas/panel/internal/testagent"
	"github.com/1mishots/mimas/panel/internal/usage"
)

// ADR-0012 over the real control endpoint: the test agent's journal (A0-06
// semantics) delivers usage batches; the panel acknowledges after commit;
// lost acknowledgements, reordered and missing batches and engine restarts
// never double or lose a counted byte, and an unknown tail is marked.

func (e *env) usageOf(right string) usage.Usage {
	e.t.Helper()
	u, err := usage.New(e.pool).Of(testCtx(e.t), right)
	if err != nil {
		e.t.Fatal(err)
	}
	return u
}

// drain delivers until the agent has nothing pending.
func drain(t *testing.T, a *testagent.Agent) {
	t.Helper()
	for range 20 {
		if len(a.Pending()) == 0 {
			return
		}
		if _, err := a.Deliver(testCtx(t), nil); err != nil {
			t.Fatal(err)
		}
	}
	t.Fatalf("still pending: %d", len(a.Pending()))
}

func TestUsageReachesTheLedgerOnceDespiteALostAck(t *testing.T) {
	e := newEnv(t)
	alice, bob := e.grant("alice", "active", 1), e.grant("bob", "active", 1)
	a := e.agent("eu-1")
	if err := a.StartEngine("run-1", []string{alice, bob}); err != nil {
		t.Fatal(err)
	}
	a.Engine.Traffic(alice, 100, 1000)
	a.Engine.Traffic(bob, 7, 70)
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	a.LoseNextUsageAck()
	if _, err := a.Deliver(testCtx(t), nil); !errors.Is(err, testagent.ErrAckLost) {
		t.Fatalf("lost acknowledgement: %v", err)
	}
	if len(a.Pending()) != 2 {
		t.Fatalf("the agent dropped batches without an acknowledgement: %d left", len(a.Pending()))
	}
	drain(t, a) // the same batches again
	if u := e.usageOf(alice); u != (usage.Usage{Up: 100, Down: 1000}) {
		t.Fatalf("alice: %+v", u)
	}
	if u := e.usageOf(bob); u != (usage.Usage{Up: 7, Down: 70}) {
		t.Fatalf("bob: %+v", u)
	}
}

// The engine restarts with bytes after the last reading: those bytes are
// a lost tail, not counted and not free; the right is marked uncertain.
func TestAnEngineRestartMarksTheUnknownTail(t *testing.T) {
	e := newEnv(t)
	alice := e.grant("alice", "active", 1)
	a := e.agent("eu-1")
	if err := a.StartEngine("run-1", []string{alice}); err != nil {
		t.Fatal(err)
	}
	a.Engine.Traffic(alice, 10, 10)
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	a.Engine.Traffic(alice, 5, 5) // never read: the run dies
	if err := a.StartEngine("run-2", []string{alice}); err != nil {
		t.Fatal(err)
	}
	a.Engine.Traffic(alice, 1, 2)
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	drain(t, a)
	if u := e.usageOf(alice); u != (usage.Usage{Up: 11, Down: 12, Uncertain: true}) {
		t.Fatalf("after a restart: %+v", u)
	}
}

func TestUsageDeliveryRefusesWhatDoesNotFit(t *testing.T) {
	e := newEnv(t)
	alice := e.grant("alice", "active", 1)
	_, cert := e.streamingNode("eu-1")
	c := e.client(&cert, 0)
	good := usage.Batch{Seq: 1, CounterEpoch: 1, EngineRun: "r", EntitlementID: alice, Kind: usage.KindUsage, Up: 1, Down: 1, CumUp: 1, CumDown: 1}
	if status, out := e.post(c, "/v1/usage", map[string]any{"batches": []usage.Batch{good}}); status != 200 || out["acked_seq"].(float64) != 1 {
		t.Fatalf("delivery: %d %v", status, out)
	}
	changed := good
	changed.Up, changed.CumUp = 2, 2
	if status, out := e.post(c, "/v1/usage", map[string]any{"batches": []usage.Batch{changed}}); status != 409 || out["error"] != "conflict" {
		t.Fatalf("changed content: %d %v", status, out)
	}
	broken := usage.Batch{Seq: 2, CounterEpoch: 1, EngineRun: "r", EntitlementID: alice, Kind: usage.KindUsage, Up: 1, Down: 1, CumUp: 5, CumDown: 2}
	if status, out := e.post(c, "/v1/usage", map[string]any{"batches": []usage.Batch{broken}}); status != 409 || out["error"] != "chain_mismatch" {
		t.Fatalf("broken chain: %d %v", status, out)
	}
	foreign := good
	foreign.Seq, foreign.EntitlementID = 2, "00000000-0000-4000-8000-000000000000"
	if status, out := e.post(c, "/v1/usage", map[string]any{"batches": []usage.Batch{foreign}}); status != 403 || out["error"] != "foreign_right" {
		t.Fatalf("a right outside the node's access state: %d %v", status, out)
	}
	if status, _ := e.post(c, "/v1/usage", map[string]any{"batches": []map[string]any{{"seq": 2, "extra": true}}}); status != 400 {
		t.Fatalf("unknown field: %d", status)
	}
	if u := e.usageOf(alice); u != (usage.Usage{Up: 1, Down: 1}) {
		t.Fatalf("usage after refusals: %+v", u)
	}
}

// A0-06 simulation against PostgreSQL through the control endpoint: random
// traffic, readings, deliveries with lost acknowledgements, reordered,
// partial and repeated batches, and engine restarts. For every right:
// counted by the panel + unknown tail = bytes the engine moved, and a
// right with an unknown tail is uncertain.
func TestUsageSimulationCountsEveryByteOnce(t *testing.T) {
	seeds, steps := 12, 60
	if testing.Short() {
		seeds = 3
	}
	// What the faults amounted to over all seeds: a run without them would
	// prove nothing.
	var ran, lostAcks, gaps, restarts, tailRights int
	defer func() {
		if ran == 0 {
			return // every seed was skipped (no database)
		}
		t.Logf("%d seeds: %d lost acknowledgements, %d deliveries with a gap, %d engine restarts, %d rights with an unknown tail",
			ran, lostAcks, gaps, restarts, tailRights)
		if lostAcks == 0 || gaps == 0 || restarts == 0 || tailRights == 0 {
			t.Errorf("the simulation did not exercise every fault")
		}
	}()
	for seed := range seeds {
		t.Run(fmt.Sprint("seed-", seed), func(t *testing.T) {
			e := newEnv(t)
			ran++
			rights := []string{e.grant("a", "active", 1), e.grant("b", "active", 1), e.grant("c", "active", 1)}
			a := e.agent("eu-1")
			rng := rand.New(rand.NewPCG(uint64(seed), 7))
			moved := map[string][2]int64{}
			tail := map[string][2]int64{}
			unread := map[string][2]int64{} // moved in the current run since the last reading
			run := 1
			if err := a.StartEngine("run-1", rights); err != nil {
				t.Fatal(err)
			}
			for range steps {
				switch op := rng.IntN(10); {
				case op < 4:
					r := rights[rng.IntN(len(rights))]
					up, down := rng.Int64N(1<<20), rng.Int64N(1<<20)
					a.Engine.Traffic(r, up, down)
					m, u := moved[r], unread[r]
					moved[r], unread[r] = [2]int64{m[0] + up, m[1] + down}, [2]int64{u[0] + up, u[1] + down}
				case op < 6:
					if err := a.Collect(); err != nil {
						t.Fatal(err)
					}
					unread = map[string][2]int64{}
				case op < 9:
					var send func([]usage.Batch) []usage.Batch
					switch rng.IntN(5) {
					case 0:
						a.LoseNextUsageAck()
						lostAcks++
					case 1: // reversed order
						send = func(b []usage.Batch) []usage.Batch { slices.Reverse(b); return b }
					case 2: // the first batch missing: a gap
						send = func(b []usage.Batch) []usage.Batch {
							if len(b) > 1 {
								gaps++
								return b[1:]
							}
							return b
						}
					case 3: // every batch twice
						send = func(b []usage.Batch) []usage.Batch {
							twice := append(slices.Clone(b), b...)
							return twice[:min(len(twice), usage.MaxBatches)]
						}
					}
					if _, err := a.Deliver(testCtx(t), send); err != nil && !errors.Is(err, testagent.ErrAckLost) {
						t.Fatal(err)
					}
				default: // the engine dies; what it moved since the last reading is unknown
					for r, u := range unread {
						tt := tail[r]
						tail[r] = [2]int64{tt[0] + u[0], tt[1] + u[1]}
					}
					unread = map[string][2]int64{}
					run++
					restarts++
					if err := a.StartEngine(fmt.Sprint("run-", run), rights); err != nil {
						t.Fatal(err)
					}
				}
			}
			if err := a.Collect(); err != nil {
				t.Fatal(err)
			}
			drain(t, a)
			for _, r := range rights {
				u := e.usageOf(r)
				m, tt := moved[r], tail[r]
				if u.Up+tt[0] != m[0] || u.Down+tt[1] != m[1] {
					t.Fatalf("right %s: counted %d/%d + tail %d/%d != moved %d/%d", r, u.Up, u.Down, tt[0], tt[1], m[0], m[1])
				}
				if tt[0] > 0 || tt[1] > 0 {
					tailRights++
				}
				if (tt[0] > 0 || tt[1] > 0) && !u.Uncertain {
					t.Fatalf("right %s has an unknown tail %v but is not uncertain", r, tt)
				}
			}
		})
	}
}
