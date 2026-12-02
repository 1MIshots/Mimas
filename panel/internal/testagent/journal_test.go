package testagent

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"testing"

	"github.com/1mishots/mimas/panel/internal/access"
	"github.com/1mishots/mimas/panel/internal/usage"
)

// The A0-06 journal rules of the test agent, without a panel.

const (
	rightA = "00000000-0000-4000-8000-00000000000a"
	rightB = "00000000-0000-4000-8000-00000000000b"
)

func newJournalAgent() *Agent {
	return &Agent{set: access.Set{}, Engine: &Engine{}, journal: journal{maxQueue: 4096}}
}

func TestCollectRecordsDeltasFromTheLastReading(t *testing.T) {
	a := newJournalAgent()
	if err := a.StartEngine("run-1", []string{rightA, rightB}); err != nil {
		t.Fatal(err)
	}
	a.Engine.Traffic(rightA, 10, 100)
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	a.Engine.Traffic(rightA, 5, 0)
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	if err := a.Collect(); err != nil { // nothing new: no batch
		t.Fatal(err)
	}
	p := a.Pending()
	want := []usage.Batch{
		{Seq: 1, CounterEpoch: 1, EngineRun: "run-1", EntitlementID: rightA, Kind: usage.KindUsage, Up: 10, Down: 100, CumUp: 10, CumDown: 100},
		{Seq: 2, CounterEpoch: 1, EngineRun: "run-1", EntitlementID: rightA, Kind: usage.KindUsage, Up: 5, Down: 0, CumUp: 15, CumDown: 100},
	}
	if len(p) != len(want) || p[0] != want[0] || p[1] != want[1] {
		t.Fatalf("pending %+v", p)
	}
}

func TestARestartGivesEveryServedRightALostRecordAndANewEpoch(t *testing.T) {
	a := newJournalAgent()
	if err := a.StartEngine("run-1", []string{rightA, rightB}); err != nil {
		t.Fatal(err)
	}
	a.Engine.Traffic(rightA, 10, 10)
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	if err := a.StartEngine("run-2", []string{rightA}); err != nil {
		t.Fatal(err)
	}
	a.Engine.Traffic(rightA, 1, 1)
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	p := a.Pending()
	if len(p) != 4 {
		t.Fatalf("pending %+v", p)
	}
	lostA, lostB, fresh := p[1], p[2], p[3]
	if lostA.Kind != usage.KindLost || lostA.EntitlementID != rightA || lostA.CounterEpoch != 1 || lostA.CumUp != 10 ||
		lostB.Kind != usage.KindLost || lostB.EntitlementID != rightB || lostB.CumUp != 0 {
		t.Fatalf("lost records: %+v %+v", lostA, lostB)
	}
	if fresh.CounterEpoch != 2 || fresh.EngineRun != "run-2" || fresh.CumUp != 1 || fresh.Up != 1 {
		t.Fatalf("new epoch from zero: %+v", fresh)
	}
}

func TestACounterThatGoesDownOrVanishesIsAnError(t *testing.T) {
	a := newJournalAgent()
	if err := a.StartEngine("run-1", []string{rightA, rightB}); err != nil {
		t.Fatal(err)
	}
	a.Engine.Traffic(rightA, 10, 10)
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	a.Engine.counters[rightA] = [2]int64{9, 10}
	if err := a.Collect(); !errors.Is(err, ErrCounterRegressed) {
		t.Fatalf("regressed counter: %v", err)
	}
	delete(a.Engine.counters, rightA)
	if err := a.Collect(); !errors.Is(err, ErrCounterMissing) {
		t.Fatalf("missing counter: %v", err)
	}
	if len(a.Pending()) != 1 {
		t.Fatalf("a failed reading recorded batches: %d", len(a.Pending()))
	}
}

func TestAFullQueueRefusesBeforeReading(t *testing.T) {
	a := newJournalAgent()
	a.SetUsageQueueLimit(1)
	if err := a.StartEngine("run-1", []string{rightA}); err != nil {
		t.Fatal(err)
	}
	a.Engine.Traffic(rightA, 1, 1)
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	a.Engine.Traffic(rightA, 1, 1)
	if err := a.Collect(); !errors.Is(err, ErrBacklog) {
		t.Fatalf("full queue: %v", err)
	}
	// The bytes stay in the engine counter and come with the next reading.
	a.journal.pending = nil
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	if p := a.Pending(); len(p) != 1 || p[0].Up != 1 || p[0].CumUp != 2 {
		t.Fatalf("after the queue emptied: %+v", p)
	}
}

func TestFinalizeRecordsTheLastReadingAndStopsServing(t *testing.T) {
	a := newJournalAgent()
	if err := a.StartEngine("run-1", []string{rightA}); err != nil {
		t.Fatal(err)
	}
	a.Engine.Traffic(rightA, 3, 4)
	if err := a.Finalize(rightA); err != nil {
		t.Fatal(err)
	}
	if p := a.Pending(); len(p) != 1 || p[0].Kind != usage.KindFinal || p[0].Up != 3 || p[0].CumDown != 4 {
		t.Fatalf("final: %+v", p)
	}
	if err := a.Finalize(rightA); !errors.Is(err, ErrNotServed) {
		t.Fatalf("finalize twice: %v", err)
	}
	a.Engine.Traffic(rightA, 1, 1) // a removed right moving bytes is a fault of the engine
	if err := a.Collect(); !errors.Is(err, ErrNotServed) {
		t.Fatalf("bytes of a right no longer served: %v", err)
	}
}

// A right removed with a final reading: its counter may stay at the final
// value or vanish; either way the other rights are read on, and the final
// bytes are not counted again (Codex review of PR #28).
func TestAFinalizedRightNeitherBlocksNorRepeats(t *testing.T) {
	a := newJournalAgent()
	if err := a.StartEngine("run-1", []string{rightA, rightB}); err != nil {
		t.Fatal(err)
	}
	a.Engine.Traffic(rightA, 4, 4)
	if err := a.Collect(); err != nil { // A has a last reading before its final one
		t.Fatal(err)
	}
	a.Engine.Traffic(rightA, 6, 6)
	a.Engine.Traffic(rightB, 1, 1)
	if err := a.Finalize(rightA); err != nil {
		t.Fatal(err)
	}
	a.Engine.Traffic(rightB, 2, 2)
	if err := a.Collect(); err != nil {
		t.Fatalf("counter kept at the final value: %v", err)
	}
	delete(a.Engine.counters, rightA) // the engine dropped it
	a.Engine.Traffic(rightB, 4, 4)
	if err := a.Collect(); err != nil {
		t.Fatalf("counter dropped after the final reading: %v", err)
	}
	var upA, upB int64
	for _, b := range a.Pending() {
		if b.EntitlementID == rightA {
			upA += b.Up
		} else {
			upB += b.Up
		}
	}
	if upA != 10 || upB != 7 {
		t.Fatalf("counted A %d (want 10, once), B %d (want 7)", upA, upB)
	}
	// An active right's missing counter is still an error.
	delete(a.Engine.counters, rightB)
	if err := a.Collect(); !errors.Is(err, ErrCounterMissing) {
		t.Fatalf("missing counter of an active right: %v", err)
	}
}

// A reading is recorded whole or not at all; refused, its bytes come with a
// later reading once there is room.
func TestAReadingThatDoesNotFitIsRefusedWhole(t *testing.T) {
	a := newJournalAgent()
	a.SetUsageQueueLimit(3)
	if err := a.StartEngine("run-1", []string{rightA, rightB}); err != nil {
		t.Fatal(err)
	}
	a.Engine.Traffic(rightA, 1, 1)
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	a.Engine.Traffic(rightA, 1, 1)
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	a.Engine.Traffic(rightA, 5, 5)
	a.Engine.Traffic(rightB, 7, 7)
	if err := a.Collect(); !errors.Is(err, ErrBacklog) || errors.Is(err, ErrQueueTooSmall) {
		t.Fatalf("two batches, one free: %v", err)
	}
	if len(a.Pending()) != 2 {
		t.Fatalf("a refused reading changed the queue: %d", len(a.Pending()))
	}
	a.journal.pending = nil // delivered
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	p := a.Pending()
	if len(p) != 2 || p[0].Up != 5 || p[0].CumUp != 7 || p[1].Up != 7 {
		t.Fatalf("the refused bytes in the next reading: %+v", p)
	}
	// More changed rights than the whole queue: refused, and said so.
	a.SetUsageQueueLimit(1)
	a.journal.pending = nil
	a.Engine.Traffic(rightA, 1, 1)
	a.Engine.Traffic(rightB, 1, 1)
	if err := a.Collect(); !errors.Is(err, ErrBacklog) || !errors.Is(err, ErrQueueTooSmall) {
		t.Fatalf("a reading larger than the queue: %v", err)
	}
}

// The lost records of a restart need room too; without it the new run does
// not start.
func TestARestartWaitsForRoomForTheLostRecords(t *testing.T) {
	a := newJournalAgent()
	a.SetUsageQueueLimit(2)
	if err := a.StartEngine("run-1", []string{rightA, rightB}); err != nil {
		t.Fatal(err)
	}
	a.Engine.Traffic(rightA, 1, 1)
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	if err := a.StartEngine("run-2", []string{rightA, rightB}); !errors.Is(err, ErrBacklog) {
		t.Fatalf("two lost records, one free: %v", err)
	}
	if a.journal.run != "run-1" || a.Engine.run != "run-1" || len(a.Pending()) != 1 {
		t.Fatalf("a refused restart changed the state: run %q/%q, %d pending", a.journal.run, a.Engine.run, len(a.Pending()))
	}
	a.journal.pending = nil
	if err := a.StartEngine("run-2", []string{rightA, rightB}); err != nil {
		t.Fatal(err)
	}
	if p := a.Pending(); len(p) != 2 || p[0].Kind != usage.KindLost {
		t.Fatalf("lost records: %+v", p)
	}
}

// ADR-0021 У1: a delivery carries the mark of the latest successful reading
// (its number and last batch) until the panel acknowledged that batch; a
// failed reading clears it (Codex review of the chain #28-#33: the panel
// must see which batches make the reading whole).
func TestADeliveryCarriesTheReadingUntilItIsStored(t *testing.T) {
	var mu sync.Mutex
	var seen []string
	acked := int64(0)
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var in struct {
			Collected *usage.Collection `json:"collected"`
		}
		_ = json.NewDecoder(r.Body).Decode(&in)
		mu.Lock()
		mark := "none"
		if in.Collected != nil {
			mark = fmt.Sprintf("%d/%d", in.Collected.ID, in.Collected.Through)
		}
		seen = append(seen, mark)
		answer := acked
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"acked_seq": answer})
	}))
	defer srv.Close()
	a := newJournalAgent()
	a.addr, a.client = strings.TrimPrefix(srv.URL, "https://"), srv.Client()
	if err := a.StartEngine("run-1", []string{rightA}); err != nil {
		t.Fatal(err)
	}
	deliver := func() {
		t.Helper()
		if _, err := a.Deliver(context.Background(), nil); err != nil {
			t.Fatal(err)
		}
	}
	deliver() // no reading yet
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	deliver() // a reading without batches: whole at once
	deliver() // nothing new
	a.Engine.Traffic(rightA, 5, 5)
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	deliver() // its batch 1 is not acknowledged yet: the mark goes again
	mu.Lock()
	acked = 1
	mu.Unlock()
	deliver() // acknowledged now
	deliver() // the mark is done
	a.Engine.Traffic(rightA, 1, 1)
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	deliver()                                  // a new reading, its batch 2 not acknowledged
	a.Engine.counters[rightA] = [2]int64{1, 1} // the next reading fails
	if err := a.Collect(); !errors.Is(err, ErrCounterRegressed) {
		t.Fatalf("regressed counter: %v", err)
	}
	deliver() // after a failed reading: the earlier mark is gone too
	want := []string{"none", "1/0", "none", "2/1", "2/1", "none", "3/2", "none"}
	mu.Lock()
	defer mu.Unlock()
	if !slices.Equal(seen, want) {
		t.Fatalf("reading marks %v, want %v", seen, want)
	}
}
