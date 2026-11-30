package usage

// Regression tests from the Codex review of PR #28 (2026-11-30), moved here
// unchanged except for formatting.

import (
	"errors"
	"math"
	"testing"
)

func TestReviewDeliveryTotalCannotWrapAcrossEpochs(t *testing.T) {
	s, pool := fixture(t)
	right := rights(t, pool, "review-overflow")[0]
	id := node(t, pool, "review-overflow")
	batches := []Batch{
		batch(1, 1, right, KindUsage, math.MaxInt64, 0, math.MaxInt64, 0),
		batch(2, 2, right, KindUsage, math.MaxInt64, 0, math.MaxInt64, 0),
		batch(3, 3, right, KindUsage, 3, 0, 3, 0),
	}
	ack, err := s.Ingest(testCtx(t), nil, id, batches)
	if !errors.Is(err, ErrInvalid) {
		total := usageOf(t, s, right)
		t.Fatalf("overflowing delivery must be rejected, got ack=%d err=%v ledger.up=%d", ack, err, total.Up)
	}
	ack, err = s.Acked(testCtx(t), id)
	if err != nil || ack != 0 {
		t.Fatalf("overflow advanced progress: %d %v", ack, err)
	}
}
