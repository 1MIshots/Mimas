package journal

import (
	"errors"
	"fmt"
	"math/rand"
	"testing"
)

// engine models one Xray process: counters keyed by email survive rmu/adu
// inside the instance and start from zero in a new instance.
type engine struct {
	instance string
	present  map[string]bool
	counters map[string]Counters
}

func (e *engine) reading() Reading {
	return Reading{Instance: e.instance, Users: copyMap(e.counters)}
}

type world struct {
	t          *testing.T
	rng        *rand.Rand
	store      *memStore
	journal    *Journal
	panel      *Panel
	engine     *engine
	users      []string
	truth      map[string]Counters // every byte the engine actually served
	lostTail   map[string]Counters // bytes after the last durable reading of a dead instance
	restarts   int
	crashes    int
	finals     int
	readds     int
	afterWrite int
}

// crashy fails 10% of saves: half before the write lands, half after it
// (rename done, then directory fsync failed).
func (w *world) crashy() {
	w.store.failSave = func() bool { return w.rng.Intn(20) == 0 }
	w.store.failAfterWrite = func() bool { return w.rng.Intn(20) == 0 }
}

// reopen simulates an Agent process crash: only durable bytes survive.
func (w *world) reopen() {
	w.crashes++
	j, err := Open(w.store)
	if err != nil {
		w.t.Fatalf("durable state unreadable after crash: %v", err)
	}
	w.journal = j
	w.resumeRevokes()
}

// resumeRevokes repeats rmu (idempotent) and finalizes, as an Agent would.
func (w *world) resumeRevokes() {
	if w.engine == nil {
		return
	}
	for _, u := range w.journal.Revoking() {
		delete(w.engine.present, u)
		if _, err := w.journal.Finalize(u, w.engine.reading()); err != nil {
			w.handle(err)
			return
		}
		w.finals++
	}
}

func (w *world) handle(err error) {
	switch {
	case errors.Is(err, errCrash):
		w.reopen()
	case errors.Is(err, errAfterWrite):
		w.afterWrite++
		if w.rng.Intn(2) == 0 {
			w.reopen() // crash: the newer bytes are found on disk
		} // else keep running with the last confirmed in-memory state
	case errors.Is(err, ErrBacklog):
	default:
		w.t.Fatalf("unexpected journal error: %v", err)
	}
}

func (w *world) startEngine() {
	durable, err := Open(w.store) // the tail is measured against durable state only
	if err != nil {
		w.t.Fatal(err)
	}
	if w.engine != nil && w.engine.instance == durable.state.Instance {
		for u, c := range w.engine.counters {
			seen := durable.state.LastSeen[u]
			tail := w.lostTail[u]
			w.lostTail[u] = Counters{Up: tail.Up + c.Up - seen.Up, Down: tail.Down + c.Down - seen.Down}
		}
	}
	w.engine = nil // the old process is gone; nothing serves until the new one starts
	w.journal = durable
	for {
		var users []string
		for _, u := range w.users {
			if w.journal.state.Authorized[u] && !w.journal.state.Revoking[u] {
				users = append(users, u)
			}
		}
		id := fmt.Sprintf("instance-%d", w.restarts)
		w.restarts++
		_, err := w.journal.StartInstance(id, users)
		if err == nil {
			w.engine = &engine{instance: id, present: map[string]bool{}, counters: map[string]Counters{}}
			for _, u := range users {
				w.engine.present[u] = true
			}
			return
		}
		if errors.Is(err, errAfterWrite) {
			w.afterWrite++
		} else if !errors.Is(err, errCrash) {
			w.t.Fatalf("start instance: %v", err)
		}
		w.crashes++
		if w.journal, err = Open(w.store); err != nil { // crash before the engine started
			w.t.Fatal(err)
		}
	}
}

func (w *world) traffic() {
	u := w.users[w.rng.Intn(len(w.users))]
	if !w.engine.present[u] {
		return
	}
	up, down := uint64(w.rng.Intn(1<<20)), uint64(w.rng.Intn(1<<22))
	c := w.engine.counters[u]
	w.engine.counters[u] = Counters{Up: c.Up + up, Down: c.Down + down}
	t := w.truth[u]
	w.truth[u] = Counters{Up: t.Up + up, Down: t.Down + down}
}

func (w *world) deliver(lossy bool) {
	pending := w.journal.Pending()
	if len(pending) == 0 || lossy && w.rng.Intn(4) == 0 {
		return // request lost
	}
	ack, err := w.panel.Ingest(pending)
	if err != nil {
		w.t.Fatalf("panel rejected node data: %v", err)
	}
	if lossy && w.rng.Intn(4) == 0 {
		return // ACK lost after the panel stored the batches
	}
	if ack > 0 {
		if err := w.journal.Ack(ack); err != nil {
			w.handle(err)
		}
	}
}

func (w *world) step() {
	switch r := w.rng.Intn(100); {
	case r < 45:
		w.traffic()
	case r < 65:
		if _, err := w.journal.Collect(w.engine.reading()); err != nil {
			w.handle(err)
		}
	case r < 80:
		w.deliver(true)
	case r < 85:
		w.reopen()
	case r < 89:
		w.startEngine()
	case r < 95:
		u := w.users[w.rng.Intn(len(w.users))]
		if !w.journal.state.Authorized[u] || w.journal.state.Revoking[u] {
			return
		}
		if err := w.journal.BeginRevoke(u); err != nil {
			w.handle(err)
			return
		}
		if w.rng.Intn(5) == 0 {
			w.reopen() // crash between persisted revoke and rmu/final
			return
		}
		delete(w.engine.present, u) // rmu confirmed: no further bytes for u
		if _, err := w.journal.Finalize(u, w.engine.reading()); err != nil {
			w.handle(err)
			return
		}
		w.finals++
	default:
		u := w.users[w.rng.Intn(len(w.users))]
		if w.journal.state.Authorized[u] || !w.journal.CanReadd(u) {
			return
		}
		if err := w.journal.Authorize(u); err != nil {
			w.handle(err)
			return
		}
		w.engine.present[u] = true // adu with the same email: counter continues
		w.readds++
	}
}

func (w *world) quiesce() {
	w.store.failSave, w.store.failAfterWrite = nil, nil
	// Done only after a successful final Collect, an empty queue and no
	// unfinished revoke; a Collect refused by backlog leaves bytes in the engine.
	for i := 0; ; i++ {
		if i > 10000 {
			w.t.Fatal("simulation did not quiesce")
		}
		w.resumeRevokes()
		_, err := w.journal.Collect(w.engine.reading())
		if err != nil && !errors.Is(err, ErrBacklog) {
			w.t.Fatalf("final collect: %v", err)
		}
		w.deliver(false)
		if err == nil && len(w.journal.Revoking()) == 0 && len(w.journal.Pending()) == 0 {
			return
		}
	}
}

func TestSimulationNeitherLosesNorDoubleCountsBytes(t *testing.T) {
	seeds, steps := 300, 400
	if testing.Short() {
		seeds = 40
	}
	var crashes, restarts, finals, readds, lostUsers, afterWrite int
	for seed := 0; seed < seeds; seed++ {
		w := &world{t: t, rng: rand.New(rand.NewSource(int64(seed))), store: &memStore{}, panel: NewPanel(),
			users: []string{"alice", "bob", "carol"}, truth: map[string]Counters{}, lostTail: map[string]Counters{}}
		if err := Init(w.store, "node-a"); err != nil {
			t.Fatal(err)
		}
		j, err := Open(w.store)
		if err != nil {
			t.Fatal(err)
		}
		for _, u := range w.users {
			if err := j.Authorize(u); err != nil {
				t.Fatal(err)
			}
		}
		w.journal = j
		w.startEngine()
		w.crashy()
		for i := 0; i < steps; i++ {
			w.step()
			w.journal.MaxPending = 1 + seed%16
		}
		w.quiesce()
		for _, u := range w.users {
			got, lost, truth := w.panel.Totals[u], w.lostTail[u], w.truth[u]
			if got.Up+lost.Up != truth.Up || got.Down+lost.Down != truth.Down {
				t.Fatalf("seed %d user %s: panel %+v + lost tail %+v != served %+v", seed, u, got, lost, truth)
			}
			if lost != (Counters{}) && !w.panel.Uncertain[u] {
				t.Fatalf("seed %d user %s: unknown tail %+v not marked uncertain", seed, u, lost)
			}
			if lost != (Counters{}) {
				lostUsers++
			}
		}
		crashes += w.crashes
		restarts += w.restarts
		finals += w.finals
		readds += w.readds
		afterWrite += w.afterWrite
	}
	t.Logf("%d seeds: %d agent crashes, %d engine instances, %d finals, %d re-adds, %d users with unknown tail, %d errors after rename",
		seeds, crashes, restarts, finals, readds, lostUsers, afterWrite)
	if crashes < seeds || restarts < 2*seeds || finals < seeds || readds < seeds || lostUsers == 0 || afterWrite < seeds {
		t.Fatal("simulation did not exercise crashes, restarts, revokes, re-adds and unknown tails")
	}
}
