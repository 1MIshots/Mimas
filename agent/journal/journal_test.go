package journal

import (
	"context"
	"crypto/sha256"
	"errors"
	"path/filepath"
	"strconv"
	"testing"
	"time"
)

var testIdentity = Identity{NodeID: "3f2b8c1e-5d4a-4b6f-9a0e-1c2d3e4f5a6b", Epoch: 1}

func testCommand(seq int64) Command {
	return Command{Ref: Ref{ID: "c" + strconv.FormatInt(seq, 10), Seq: seq, Epoch: 1},
		Kind: "ping", PayloadHash: sha256.Sum256([]byte("{}")), Deadline: time.Now().Add(time.Hour).Truncate(time.Second)}
}

func TestCommittedIntentSurvivesReopenWithoutAnotherPermit(t *testing.T) {
	ctx := context.Background()
	dir := filepath.Join(t.TempDir(), "state")
	s, err := Create(ctx, dir, testIdentity)
	if err != nil {
		t.Fatal(err)
	}
	c := testCommand(1)
	r, err := s.Prepare(ctx, c)
	if err != nil || r.Permit == nil || r.State != NeedsCheck {
		t.Fatalf("prepare: %+v %v", r, err)
	}
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	s, err = Open(ctx, dir, testIdentity)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	r, err = s.Prepare(ctx, c)
	if err != nil || r.Permit != nil || r.State != NeedsCheck {
		t.Fatalf("uncertain attempt was reissued: %+v %v", r, err)
	}
}

func TestCompletedResultAndHighWaterSurviveCleanupAndReopen(t *testing.T) {
	ctx := context.Background()
	dir := filepath.Join(t.TempDir(), "state")
	s, err := Create(ctx, dir, testIdentity)
	if err != nil {
		t.Fatal(err)
	}
	c := testCommand(1)
	r, err := s.Prepare(ctx, c)
	if err != nil {
		t.Fatal(err)
	}
	result := Result{State: Applied}
	if _, err := s.Complete(ctx, r.Permit, result); err != nil {
		t.Fatal(err)
	}
	if err := s.Confirm(ctx, c.Ref, result); err != nil {
		t.Fatal(err)
	}
	if n, err := s.Prune(ctx); err != nil || n != 1 {
		t.Fatalf("prune: %d %v", n, err)
	}
	if err := s.Close(); err != nil {
		t.Fatal(err)
	}
	s, err = Open(ctx, dir, testIdentity)
	if err != nil {
		t.Fatal(err)
	}
	defer s.Close()
	if _, err := s.Prepare(ctx, c); !errors.Is(err, ErrReplay) {
		t.Fatalf("old command accepted: %v", err)
	}
	stats, err := s.Stats(ctx)
	if err != nil || stats.HighWater != 1 || stats.Entries != 0 {
		t.Fatalf("stats: %+v %v", stats, err)
	}
}
