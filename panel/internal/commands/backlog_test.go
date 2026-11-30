package commands

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"testing"
	"time"
)

// Codex upstream review 2026-11-30: the delivery window (8) bounds what a
// node holds unfinished, not the queue. The queue of a node is bounded by
// count and by payload bytes; sequence numbers come from a per-node counter
// and are never reused, also after history is removed.

func TestSequenceNumbersAreNeverReusedAfterHistoryRemoval(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	var old []Command
	for i := 1; i <= 3; i++ {
		old = append(old, ping(t, s, n, i))
	}
	if _, _, err := s.Poll(testCtx(t), n); err != nil {
		t.Fatal(err)
	}
	for _, c := range old {
		if err := s.Ack(testCtx(t), n, Ack{CommandID: c.ID, Seq: c.Seq, State: StateApplied}); err != nil {
			t.Fatal(err)
		}
	}
	// The finished history is removed (what a future retention job does).
	if _, err := pool.Exec(testCtx(t), `DELETE FROM mimas.commands WHERE node_id = $1`, n); err != nil {
		t.Fatal(err)
	}
	next := ping(t, s, n, 4)
	if next.Seq != 4 {
		t.Fatalf("after history removal the next command is seq %d, want 4", next.Seq)
	}
	// An old acknowledgement of a removed command changes nothing.
	if err := s.Ack(testCtx(t), n, Ack{CommandID: old[0].ID, Seq: 1, State: StateApplied}); !errors.Is(err, ErrNotFound) {
		t.Fatalf("acknowledgement of a removed command: %v", err)
	}
	// An acknowledgement that names the new command with an old seq is a conflict.
	if _, _, err := s.Poll(testCtx(t), n); err != nil {
		t.Fatal(err)
	}
	if err := s.Ack(testCtx(t), n, Ack{CommandID: next.ID, Seq: 1, State: StateApplied}); !errors.Is(err, ErrConflict) {
		t.Fatalf("acknowledgement with an old seq: %v", err)
	}
	list, _ := s.List(testCtx(t), n, 0, 1000)
	if len(list) != 1 || list[0].State != StateDelivered {
		t.Fatalf("queue after old acknowledgements: %+v", list)
	}
}

func TestTheBacklogIsBoundedByCount(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	defer func(old int) { MaxBacklog = old }(MaxBacklog)
	MaxBacklog = 5
	var queued []Command
	for i := range 5 {
		queued = append(queued, ping(t, s, n, i))
	}
	if _, err := s.Enqueue(testCtx(t), n, KindPing, json.RawMessage(`{"n":6}`), time.Hour); !errors.Is(err, ErrBacklog) {
		t.Fatalf("sixth unfinished command: %v", err)
	}
	// Another node's queue is its own.
	other := node(t, s, pool, "b", KindPing)
	ping(t, s, other, 1)
	// A finished command frees its place; the refused one took no number.
	if _, _, err := s.Poll(testCtx(t), n); err != nil {
		t.Fatal(err)
	}
	if err := s.Ack(testCtx(t), n, Ack{CommandID: queued[0].ID, Seq: queued[0].Seq, State: StateApplied}); err != nil {
		t.Fatal(err)
	}
	if c, err := s.Enqueue(testCtx(t), n, KindPing, json.RawMessage(`{"n":6}`), time.Hour); err != nil || c.Seq != 6 {
		t.Fatalf("after one finished: %+v %v", c, err)
	}
}

func TestTheBacklogIsBoundedByPayloadBytes(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	defer func(old int64) { MaxBacklogBytes = old }(MaxBacklogBytes)
	MaxBacklogBytes = 30 << 10
	big := json.RawMessage(`{"pad":"` + strings.Repeat("x", 15<<10) + `"}`)
	if _, err := s.Enqueue(testCtx(t), n, KindPing, big, time.Hour); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Enqueue(testCtx(t), n, KindPing, big, time.Hour); !errors.Is(err, ErrBacklog) {
		t.Fatalf("second 15 KiB payload over a 30 KiB budget: %v", err)
	}
	if _, err := s.Enqueue(testCtx(t), n, KindPing, json.RawMessage(`{"n":1}`), time.Hour); err != nil {
		t.Fatalf("a small payload still fits: %v", err)
	}
}

// Two commands queued at once at the limit: the node row lock makes the
// count and the insert one step, so exactly one is queued. The test holds
// the node row so that both are waiting before either counts.
func TestTheBacklogLimitHoldsForConcurrentEnqueues(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	defer func(old int) { MaxBacklog = old }(MaxBacklog)
	MaxBacklog = 1
	hold, err := pool.Begin(testCtx(t))
	if err != nil {
		t.Fatal(err)
	}
	defer hold.Rollback(testCtx(t))
	if _, err := hold.Exec(testCtx(t), `SELECT 1 FROM mimas.nodes WHERE id = $1 FOR UPDATE`, n); err != nil {
		t.Fatal(err)
	}
	results := make(chan error, 2)
	for i := range 2 {
		go func() {
			_, err := s.Enqueue(context.Background(), n, KindPing, json.RawMessage(fmt.Sprintf(`{"n":%d}`, i)), time.Hour)
			results <- err
		}()
	}
	deadline := time.Now().Add(5 * time.Second)
	for {
		var waiting int
		if err := pool.QueryRow(testCtx(t), `SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()
			AND wait_event_type = 'Lock'`).Scan(&waiting); err != nil {
			t.Fatal(err)
		}
		if waiting >= 2 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("%d enqueues waiting, want 2", waiting)
		}
		time.Sleep(10 * time.Millisecond)
	}
	if err := hold.Commit(testCtx(t)); err != nil {
		t.Fatal(err)
	}
	queued, refused := 0, 0
	for range 2 {
		switch err := <-results; {
		case err == nil:
			queued++
		case errors.Is(err, ErrBacklog):
			refused++
		default:
			t.Fatal(err)
		}
	}
	if queued != 1 || refused != 1 {
		t.Fatalf("at a limit of 1: %d queued, %d refused", queued, refused)
	}
}
