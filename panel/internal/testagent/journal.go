package testagent

import (
	"context"
	"errors"
	"fmt"
	"maps"
	"net/http"
	"slices"
	"sync"

	"github.com/1mishots/mimas/panel/internal/usage"
)

// The usage journal of the test agent (A1 step 7, ADR-0012), the semantics
// of the A0-06 journal kept in memory: counters are read cumulative and never
// reset; the delta is taken from the last reading of the same engine run and
// recorded together with the new batch before anything is sent; a batch is
// dropped only after the panel's acknowledgement; a new engine run starts a
// new counter epoch from zero and gives every right the old run served a
// lost record (its tail is unknown). The real agent keeps this on disk
// (SQLite, ADR-0012); crash and fsync tests belong to phase B.

var (
	ErrCounterRegressed = errors.New("an engine counter went down within one run")
	ErrCounterMissing   = errors.New("a known engine counter is missing within one run")
	ErrBacklog          = errors.New("the usage queue is full; bytes stay in the engine counters")
	ErrNotServed        = errors.New("the right is not served by this engine run")
)

// Engine is a double of the engine's per-right counters: cumulative within
// one run, gone with the run.
type Engine struct {
	mu       sync.Mutex
	run      string
	counters map[string][2]int64
}

// Traffic adds bytes to a right's counters, as the engine would.
func (e *Engine) Traffic(entitlementID string, up, down int64) {
	e.mu.Lock()
	defer e.mu.Unlock()
	c := e.counters[entitlementID]
	e.counters[entitlementID] = [2]int64{c[0] + up, c[1] + down}
}

func (e *Engine) read() (string, map[string][2]int64) {
	e.mu.Lock()
	defer e.mu.Unlock()
	return e.run, maps.Clone(e.counters)
}

// journal is the agent's durable usage state.
type journal struct {
	epoch    int64
	run      string
	served   map[string]bool
	lastSeen map[string][2]int64
	nextSeq  int64
	pending  []usage.Batch
	maxQueue int
}

func (j *journal) issue(right, kind string, up, down int64, cum [2]int64) usage.Batch {
	j.nextSeq++
	b := usage.Batch{Seq: j.nextSeq, CounterEpoch: j.epoch, EngineRun: j.run, EntitlementID: right, Kind: kind,
		Up: up, Down: down, CumUp: cum[0], CumDown: cum[1]}
	j.pending = append(j.pending, b)
	return b
}

// StartEngine records a new engine run before it starts: every right the
// previous run served gets a lost record, and a new counter epoch begins.
// The engine double's counters start from zero.
func (a *Agent) StartEngine(run string, rights []string) {
	a.mu.Lock()
	defer a.mu.Unlock()
	j := &a.journal
	if j.run != "" {
		for _, right := range slices.Sorted(maps.Keys(j.served)) {
			j.issue(right, usage.KindLost, 0, 0, j.lastSeen[right])
		}
	}
	j.epoch++
	j.run = run
	j.served = map[string]bool{}
	for _, right := range rights {
		j.served[right] = true
	}
	j.lastSeen = map[string][2]int64{}
	a.Engine.mu.Lock()
	a.Engine.run, a.Engine.counters = run, map[string][2]int64{}
	a.Engine.mu.Unlock()
}

// Collect reads the engine counters without reset and records the bytes
// since the last reading as batches. A counter that went down or vanished
// within the run is an error, not zero; a full queue refuses before reading.
func (a *Agent) Collect() error {
	a.mu.Lock()
	defer a.mu.Unlock()
	j := &a.journal
	if len(j.pending) >= j.maxQueue {
		return ErrBacklog
	}
	run, counters := a.Engine.read()
	if run != j.run {
		return fmt.Errorf("reading of engine run %q, journal at %q", run, j.run)
	}
	for right := range j.lastSeen {
		if _, ok := counters[right]; !ok {
			return fmt.Errorf("%w: %s", ErrCounterMissing, right)
		}
	}
	next := maps.Clone(j.lastSeen)
	type change struct {
		right    string
		up, down int64
		cum      [2]int64
	}
	var changes []change
	for _, right := range slices.Sorted(maps.Keys(counters)) {
		if !j.served[right] {
			return fmt.Errorf("%w: %s", ErrNotServed, right)
		}
		cur, prev := counters[right], next[right]
		if cur[0] < prev[0] || cur[1] < prev[1] {
			return fmt.Errorf("%w: %s", ErrCounterRegressed, right)
		}
		next[right] = cur
		if cur != prev {
			changes = append(changes, change{right, cur[0] - prev[0], cur[1] - prev[1], cur})
		}
	}
	// The new last reading and its batches are recorded together, before
	// anything is sent.
	j.lastSeen = next
	for _, c := range changes {
		j.issue(c.right, usage.KindUsage, c.up, c.down, c.cum)
	}
	return nil
}

// Finalize records the final reading of a right after the engine confirmed
// its removal; the right is no longer served by this run.
func (a *Agent) Finalize(right string) error {
	a.mu.Lock()
	defer a.mu.Unlock()
	j := &a.journal
	if !j.served[right] {
		return fmt.Errorf("%w: %s", ErrNotServed, right)
	}
	if len(j.pending) >= j.maxQueue {
		return ErrBacklog
	}
	_, counters := a.Engine.read()
	cur, prev := counters[right], j.lastSeen[right]
	if cur[0] < prev[0] || cur[1] < prev[1] {
		return fmt.Errorf("%w: %s", ErrCounterRegressed, right)
	}
	j.lastSeen[right] = cur
	j.issue(right, usage.KindFinal, cur[0]-prev[0], cur[1]-prev[1], cur)
	delete(j.served, right)
	return nil
}

// Pending returns the batches not yet acknowledged.
func (a *Agent) Pending() []usage.Batch {
	a.mu.Lock()
	defer a.mu.Unlock()
	return slices.Clone(a.journal.pending)
}

// LoseNextUsageAck makes the next delivery drop the panel's answer after the
// panel stored the batches: a lost acknowledgement.
func (a *Agent) LoseNextUsageAck() {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.loseAck = true
}

// ErrAckLost: the delivery reached the panel but its answer was dropped.
var ErrAckLost = errors.New("the acknowledgement of the delivery was lost")

// Deliver sends the pending batches (at most usage.MaxBatches, oldest
// first) and drops those the panel acknowledged. send, if not nil, chooses
// which of them go (a test fault: reordered or missing batches).
func (a *Agent) Deliver(ctx context.Context, send func([]usage.Batch) []usage.Batch) (int64, error) {
	a.mu.Lock()
	batches := slices.Clone(a.journal.pending)
	lose := a.loseAck
	a.loseAck = false
	a.mu.Unlock()
	if len(batches) > usage.MaxBatches {
		batches = batches[:usage.MaxBatches]
	}
	if send != nil {
		batches = send(batches)
	}
	var out struct {
		AckedSeq int64  `json:"acked_seq"`
		Error    string `json:"error"`
	}
	status, err := a.post(ctx, "/v1/usage", map[string]any{"batches": batches}, &out)
	if err != nil {
		return 0, err
	}
	if lose {
		return 0, ErrAckLost
	}
	if status != http.StatusOK {
		return 0, fmt.Errorf("usage delivery: %d %s", status, out.Error)
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if out.AckedSeq > a.journal.nextSeq {
		return 0, fmt.Errorf("the panel acknowledged %d, beyond the last batch %d", out.AckedSeq, a.journal.nextSeq)
	}
	a.journal.pending = slices.DeleteFunc(a.journal.pending, func(b usage.Batch) bool { return b.Seq <= out.AckedSeq })
	return out.AckedSeq, nil
}

// SetUsageQueueLimit bounds the pending batches (a test of the bounded queue).
func (a *Agent) SetUsageQueueLimit(n int) {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.journal.maxQueue = n
}
