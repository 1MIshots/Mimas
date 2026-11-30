package testagent

import (
	"errors"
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
	a.StartEngine("run-1", []string{rightA, rightB})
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
	a.StartEngine("run-1", []string{rightA, rightB})
	a.Engine.Traffic(rightA, 10, 10)
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	a.StartEngine("run-2", []string{rightA})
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
	a.StartEngine("run-1", []string{rightA, rightB})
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
	a.StartEngine("run-1", []string{rightA})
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
	a.StartEngine("run-1", []string{rightA})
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
