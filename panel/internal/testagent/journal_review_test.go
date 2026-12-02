package testagent

// Regression tests from the Codex review of PR #28 (2026-11-30), moved here
// unchanged except for formatting.

import (
	"errors"
	"github.com/1mishots/mimas/panel/internal/usage"
	"testing"
)

func TestReviewFinalizingOneRightDoesNotStopOtherCounters(t *testing.T) {
	a := newJournalAgent()
	a.StartEngine("run-review", []string{rightA, rightB})
	a.Engine.Traffic(rightA, 10, 0)
	a.Engine.Traffic(rightB, 20, 0)
	if err := a.Collect(); err != nil {
		t.Fatal(err)
	}
	if err := a.Finalize(rightA); err != nil {
		t.Fatal(err)
	}
	// The double, like retained cumulative Xray stats, keeps the final counter.
	a.Engine.Traffic(rightB, 5, 0)
	if err := a.Collect(); err != nil {
		t.Fatalf("finalizing A stopped collection for active B: %v", err)
	}
	pending := a.Pending()
	last := pending[len(pending)-1]
	if last.EntitlementID != rightB || last.Kind != usage.KindUsage || last.Up != 5 {
		t.Fatalf("B's new traffic missing: %+v", last)
	}
}

func TestReviewCollectRespectsRemainingQueueCapacity(t *testing.T) {
	a := newJournalAgent()
	a.SetUsageQueueLimit(1)
	a.StartEngine("run-review", []string{rightA, rightB})
	a.Engine.Traffic(rightA, 1, 0)
	a.Engine.Traffic(rightB, 1, 0)
	err := a.Collect()
	if !errors.Is(err, ErrBacklog) || len(a.Pending()) != 0 {
		t.Fatalf("collection exceeded capacity instead of leaving counters for a later read: err=%v pending=%d limit=1", err, len(a.Pending()))
	}
}
