package control

import (
	"errors"
	"fmt"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/testagent"
	"github.com/1mishots/mimas/panel/internal/usage"
)

// Codex review of the chain #28-#33 (2026-12-01): a reading larger than one
// delivery made the node fresh with its first part. Over the real control
// endpoint: more than usage.MaxBatches batches, a second reading before the
// first is delivered, a gap, a lost answer and a repeat.
func TestFreshnessWaitsForEveryBatchOfTheReading(t *testing.T) {
	e := newEnv(t)
	var rights []string
	for i := range usage.MaxBatches + 1 {
		rights = append(rights, e.grant(fmt.Sprintf("fresh%03d", i), "active", 1))
	}
	a := e.agent("eu-1")
	if err := a.StartEngine("run-1", rights); err != nil {
		t.Fatal(err)
	}
	for _, id := range rights {
		a.Engine.Traffic(id, 1, 1)
	}
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	last := rights[len(rights)-1]
	pending := a.Pending()
	lastRight := pending[len(pending)-1].EntitlementID
	collectedAt := func() *time.Time {
		var at *time.Time
		if err := e.pool.QueryRow(testCtx(t), `SELECT collected_at FROM mimas.usage_progress WHERE node_id = $1`, a.NodeID).Scan(&at); err != nil {
			t.Fatal(err)
		}
		return at
	}
	report := func(id string) usage.Report {
		r, err := usage.New(e.pool).Report(testCtx(t), id)
		if err != nil {
			t.Fatal(err)
		}
		return r
	}
	// The first part of the reading: nothing is fresh yet.
	if acked, err := a.Deliver(testCtx(t), nil); err != nil || acked != usage.MaxBatches {
		t.Fatalf("first part: %d %v", acked, err)
	}
	if at := collectedAt(); at != nil {
		t.Fatalf("fresh after a part of the reading: %v", at)
	}
	if r := report(lastRight); r.State == usage.StateConfirmed {
		t.Fatalf("an undelivered batch is shown as confirmed: %+v", r)
	}
	// A second reading before the first is delivered; then a delivery with
	// the first reading's last batch missing (a gap).
	a.Engine.Traffic(rights[0], 1, 1)
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	missing := int64(usage.MaxBatches + 1)
	if _, err := a.Deliver(testCtx(t), func(b []usage.Batch) []usage.Batch {
		var out []usage.Batch
		for _, x := range b {
			if x.Seq != missing {
				out = append(out, x)
			}
		}
		return out
	}); err != nil {
		t.Fatal(err)
	}
	if at := collectedAt(); at != nil {
		t.Fatalf("fresh after a gap: %v", at)
	}
	// Everything arrives but the answer is lost: fresh once.
	a.LoseNextUsageAck()
	if _, err := a.Deliver(testCtx(t), nil); !errors.Is(err, testagent.ErrAckLost) {
		t.Fatalf("lost answer: %v", err)
	}
	first := collectedAt()
	if first == nil {
		t.Fatal("not fresh after the whole reading was stored")
	}
	if r := report(last); r.State != usage.StateConfirmed || r.Up != 1 || r.Down != 1 {
		t.Fatalf("the last right after the whole reading: %+v", r)
	}
	// The agent repeats the delivery with the same reading: no new freshness.
	if _, err := a.Deliver(testCtx(t), nil); err != nil {
		t.Fatal(err)
	}
	if again := collectedAt(); again == nil || !again.Equal(*first) {
		t.Fatalf("the same reading refreshed again: %v, first %v", again, first)
	}
	if len(a.Pending()) != 0 {
		t.Fatalf("%d batches left", len(a.Pending()))
	}
	// A new reading without changes: an honest confirmed zero, fresh again.
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	if _, err := a.Deliver(testCtx(t), nil); err != nil {
		t.Fatal(err)
	}
	if latest := collectedAt(); latest == nil || !latest.After(*first) {
		t.Fatalf("a new reading did not refresh: %v, first %v", latest, first)
	}
}
