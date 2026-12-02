package commands

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/schema"
)

// ADR-0007, MIM-NODE-002/004: a persistent per-node queue. Sequence numbers
// have no gaps, a redelivered command is byte-for-byte the same, only a
// final acknowledgement finishes it, and nothing is sent that the node did
// not declare.

func testCtx(t *testing.T) context.Context {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	t.Cleanup(cancel)
	return ctx
}

func fixture(t *testing.T) (*Store, *pgxpool.Pool) {
	t.Helper()
	database := dbtest.Fresh(t)
	if _, err := schema.Migrate(testCtx(t), database.OwnerURL); err != nil {
		t.Fatal(err)
	}
	pool, err := db.Open(testCtx(t), database.AppURL)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(pool.Close)
	return New(pool), pool
}

// node creates a node that declared kinds in its hello.
func node(t *testing.T, s *Store, pool *pgxpool.Pool, name string, kinds ...string) string {
	t.Helper()
	var id string
	if err := pool.QueryRow(testCtx(t), `INSERT INTO mimas.nodes (name) VALUES ($1) RETURNING id`, name).Scan(&id); err != nil {
		t.Fatal(err)
	}
	if err := s.SetKinds(testCtx(t), id, kinds); err != nil {
		t.Fatal(err)
	}
	return id
}

func ping(t *testing.T, s *Store, nodeID string, n int) Command {
	t.Helper()
	c, err := s.Enqueue(testCtx(t), nodeID, KindPing, json.RawMessage(fmt.Sprintf(`{"n": %d}`, n)), time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	return c
}

func TestEnqueueNumbersCommandsPerNodeWithoutGaps(t *testing.T) {
	s, pool := fixture(t)
	a, b := node(t, s, pool, "a", KindPing), node(t, s, pool, "b", KindPing)
	for i := 1; i <= 3; i++ {
		if c := ping(t, s, a, i); c.Seq != int64(i) || c.State != StateQueued {
			t.Fatalf("command %d of a: %+v", i, c)
		}
	}
	if c := ping(t, s, b, 1); c.Seq != 1 {
		t.Fatalf("first command of b has seq %d", c.Seq)
	}
	var wg sync.WaitGroup
	for i := range 20 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if _, err := s.Enqueue(context.Background(), b, KindPing, json.RawMessage(fmt.Sprintf(`{"p":%d}`, i)), time.Hour); err != nil {
				t.Error(err)
			}
		}()
	}
	wg.Wait()
	list, _ := s.List(testCtx(t), b, 0, 1000)
	for i, c := range list {
		if c.Seq != int64(i+1) {
			t.Fatalf("seq %d at position %d: a gap or a duplicate", c.Seq, i)
		}
	}
	if len(list) != 21 {
		t.Fatalf("%d commands of b", len(list))
	}
}

func TestEnqueueRefusesWhatTheNodeDidNotDeclareWithoutTakingANumber(t *testing.T) {
	s, pool := fixture(t)
	silent := node(t, s, pool, "silent")
	if _, err := s.Enqueue(testCtx(t), silent, KindPing, json.RawMessage(`{}`), time.Hour); !errors.Is(err, ErrUnsupported) {
		t.Fatalf("command for a node that declared nothing: %v", err)
	}
	if err := s.SetKinds(testCtx(t), silent, []string{KindPing}); err != nil {
		t.Fatal(err)
	}
	if c := ping(t, s, silent, 1); c.Seq != 1 {
		t.Fatalf("a refused command took a number: first seq %d", c.Seq)
	}
	for name, try := range map[string]func() error{
		"unknown kind": func() error {
			_, err := s.Enqueue(testCtx(t), silent, "shell", json.RawMessage(`{}`), time.Hour)
			return err
		},
		"payload not an object": func() error {
			_, err := s.Enqueue(testCtx(t), silent, KindPing, json.RawMessage(`[1]`), time.Hour)
			return err
		},
		"payload not JSON": func() error {
			_, err := s.Enqueue(testCtx(t), silent, KindPing, json.RawMessage(`{`), time.Hour)
			return err
		},
		"payload too large": func() error {
			_, err := s.Enqueue(testCtx(t), silent, KindPing, json.RawMessage(`{"x":"`+strings.Repeat("a", 20000)+`"}`), time.Hour)
			return err
		},
		"no deadline": func() error {
			_, err := s.Enqueue(testCtx(t), silent, KindPing, json.RawMessage(`{}`), 0)
			return err
		},
		"deadline too far": func() error {
			_, err := s.Enqueue(testCtx(t), silent, KindPing, json.RawMessage(`{}`), 25*time.Hour)
			return err
		},
	} {
		if err := try(); !errors.Is(err, ErrInvalid) {
			t.Fatalf("%s: %v", name, err)
		}
	}
	if _, err := s.Enqueue(testCtx(t), "00000000-0000-0000-0000-000000000000", KindPing, json.RawMessage(`{}`), time.Hour); !errors.Is(err, ErrNotFound) {
		t.Fatalf("unknown node: %v", err)
	}
	if list, _ := s.List(testCtx(t), silent, 0, 1000); len(list) != 1 {
		t.Fatalf("refused commands were stored: %+v", list)
	}
}

func TestPollDeliversInOrderWithinAWindowAndRedeliversTheSameBytes(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	for i := 1; i <= Window+3; i++ {
		ping(t, s, n, i)
	}
	first, blocked, err := s.Poll(testCtx(t), n)
	if err != nil || blocked != nil || len(first) != Window {
		t.Fatalf("poll: %d commands, blocked %+v, %v", len(first), blocked, err)
	}
	for i, c := range first {
		sum := sha256.Sum256(c.Payload)
		if c.Seq != int64(i+1) || c.State != StateDelivered || c.Checksum != hex.EncodeToString(sum[:]) {
			t.Fatalf("delivered %+v", c)
		}
	}
	// Nothing was acknowledged: the same commands come again, unchanged.
	again, _, _ := s.Poll(testCtx(t), n)
	if len(again) != Window {
		t.Fatalf("redelivery: %d", len(again))
	}
	for i := range again {
		if again[i].ID != first[i].ID || again[i].Seq != first[i].Seq || string(again[i].Payload) != string(first[i].Payload) ||
			again[i].Checksum != first[i].Checksum || !again[i].Deadline.Equal(first[i].Deadline) || again[i].DeliveryCount != 2 {
			t.Fatalf("redelivered command changed: %+v vs %+v", again[i], first[i])
		}
	}
	// Acknowledging the first moves the window by one.
	if err := s.Ack(testCtx(t), n, Ack{CommandID: first[0].ID, Seq: 1, State: StateApplied}); err != nil {
		t.Fatal(err)
	}
	moved, _, _ := s.Poll(testCtx(t), n)
	if len(moved) != Window || moved[0].Seq != 2 || moved[Window-1].Seq != Window+1 {
		t.Fatalf("window after one ack: %d..%d", moved[0].Seq, moved[len(moved)-1].Seq)
	}
}

func TestOnlyAFinalAcknowledgementFinishesACommandAndOnlyOnce(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	c := ping(t, s, n, 1)
	queued := ping(t, s, n, 2)
	if err := s.Ack(testCtx(t), n, Ack{CommandID: c.ID, Seq: 1, State: StateApplied}); !errors.Is(err, ErrNotDelivered) {
		t.Fatalf("ack before delivery: %v", err)
	}
	delivered, _, _ := s.Poll(testCtx(t), n)
	if len(delivered) != 2 {
		t.Fatalf("poll: %d", len(delivered))
	}
	// Each refusal must be for its own reason: a surviving mutation showed
	// that a reason of NUL bytes failed in PostgreSQL even without the length
	// check, so a plain "some error" proved nothing.
	for _, bad := range []struct {
		ack  Ack
		want error
	}{
		{Ack{CommandID: c.ID, Seq: 1, State: StateDelivered}, ErrInvalid},
		{Ack{CommandID: c.ID, Seq: 1, State: "accepted"}, ErrInvalid},
		{Ack{CommandID: c.ID, Seq: 2, State: StateApplied}, ErrConflict},
		{Ack{CommandID: c.ID, Seq: 1, State: StateApplied, Reason: strings.Repeat("a", 501)}, ErrInvalid},
	} {
		if err := s.Ack(testCtx(t), n, bad.ack); !errors.Is(err, bad.want) {
			t.Fatalf("ack %+v: %v, want %v", bad.ack, err, bad.want)
		}
	}
	if err := s.Ack(testCtx(t), n, Ack{CommandID: c.ID, Seq: 1, State: StateApplied}); err != nil {
		t.Fatal(err)
	}
	// A repeated acknowledgement is harmless; a different final state is not.
	if err := s.Ack(testCtx(t), n, Ack{CommandID: c.ID, Seq: 1, State: StateApplied}); err != nil {
		t.Fatalf("repeated ack: %v", err)
	}
	if err := s.Ack(testCtx(t), n, Ack{CommandID: c.ID, Seq: 1, State: StateFailed}); !errors.Is(err, ErrConflict) {
		t.Fatalf("conflicting ack: %v", err)
	}
	if err := s.Ack(testCtx(t), n, Ack{CommandID: queued.ID, Seq: 2, State: StateNeedsCheck, Reason: "crashed after accepting"}); err != nil {
		t.Fatal(err)
	}
	list, _ := s.List(testCtx(t), n, 0, 1000)
	if list[0].State != StateApplied || list[0].FinishedAt == nil || list[1].State != StateNeedsCheck || list[1].Reason != "crashed after accepting" {
		t.Fatalf("states: %+v", list)
	}
	// Finished commands, needs_check included, are never sent again: no blind re-run.
	// The error is checked too: a surviving mutation showed that a poll
	// failing on a database constraint also returned no commands.
	if again, blocked, err := s.Poll(testCtx(t), n); err != nil || blocked != nil || len(again) != 0 {
		t.Fatalf("finished commands redelivered: %+v %+v %v", again, blocked, err)
	}
	if err := s.Ack(testCtx(t), n, Ack{CommandID: "00000000-0000-0000-0000-000000000000", Seq: 1, State: StateApplied}); !errors.Is(err, ErrNotFound) {
		t.Fatalf("unknown command: %v", err)
	}
}

func TestANodeCannotAcknowledgeOrReceiveAnotherNodesCommands(t *testing.T) {
	s, pool := fixture(t)
	a, b := node(t, s, pool, "a", KindPing), node(t, s, pool, "b", KindPing)
	c := ping(t, s, a, 1)
	if got, _, err := s.Poll(testCtx(t), b); err != nil || len(got) != 0 {
		t.Fatalf("b received a's commands: %+v %v", got, err)
	}
	s.Poll(testCtx(t), a)
	if err := s.Ack(testCtx(t), b, Ack{CommandID: c.ID, Seq: 1, State: StateApplied}); !errors.Is(err, ErrForbidden) {
		t.Fatalf("b acknowledged a's command: %v", err)
	}
	if list, _ := s.List(testCtx(t), a, 0, 1000); list[0].State != StateDelivered {
		t.Fatalf("a's command after b's ack: %+v", list[0])
	}
}

// N/N-1 (MIM-NODE-004): a node that comes back with an older agent and no
// longer declares a kind does not receive it. The queue waits at that
// command, which is visibly blocked; later commands are not sent past it,
// so the node never sees a gap in the sequence.
func TestAnUnsupportedPendingCommandBlocksTheQueueVisibly(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	ping(t, s, n, 1)
	ping(t, s, n, 2)
	if err := s.SetKinds(testCtx(t), n, nil); err != nil {
		t.Fatal(err)
	}
	got, blocked, err := s.Poll(testCtx(t), n)
	if err != nil || len(got) != 0 || blocked == nil || blocked.Seq != 1 || blocked.Reason == "" {
		t.Fatalf("poll by a node without ping: %+v %+v %v", got, blocked, err)
	}
	list, _ := s.List(testCtx(t), n, 0, 1000)
	if list[0].State != StateQueued || list[0].BlockedReason == "" || list[0].DeliveryCount != 0 {
		t.Fatalf("blocked command: %+v", list[0])
	}
	if err := s.SetKinds(testCtx(t), n, []string{KindPing, "future-kind"}); err != nil {
		t.Fatal(err)
	}
	got, blocked, _ = s.Poll(testCtx(t), n)
	if len(got) != 2 || blocked != nil {
		t.Fatalf("after the node declared ping again: %+v %+v", got, blocked)
	}
	if list, _ = s.List(testCtx(t), n, 0, 1000); list[0].BlockedReason != "" {
		t.Fatal("blocked reason not cleared on delivery")
	}
}

func TestDeclaredKindsAreBounded(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a")
	many := make([]string, 33)
	for i := range many {
		many[i] = fmt.Sprintf("k%d", i)
	}
	for _, kinds := range [][]string{many, {string(make([]byte, 65))}, {""}} {
		if err := s.SetKinds(testCtx(t), n, kinds); !errors.Is(err, ErrInvalid) {
			t.Fatalf("kinds %d: %v", len(kinds), err)
		}
	}
}

// ADR-0021 Н2 changes the A0-02 rule "the panel still delivers an expired
// command for the node to refuse": an overdue command that was never
// delivered is expired by the panel and not sent; the node still refuses an
// expired command by its own clock, and the floor lets its high-water mark
// pass the number.
func TestTheDeadlineIsFixedAndAnOverdueCommandIsNotSent(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	c := ping(t, s, n, 1)
	if d := time.Until(c.Deadline); d < 59*time.Minute || d > 61*time.Minute {
		t.Fatalf("deadline in %v", d)
	}
	if _, err := pool.Exec(testCtx(t), `UPDATE mimas.commands SET created_at = now() - interval '2 hours', deadline = now() - interval '1 second'`); err != nil {
		t.Fatal(err)
	}
	got, _, err := s.Poll(testCtx(t), n)
	if err != nil || len(got) != 0 {
		t.Fatalf("overdue command sent: %+v %v", got, err)
	}
	if after, err := s.List(testCtx(t), n, 0, 10); err != nil || len(after) != 1 || after[0].State != StateExpired ||
		after[0].Deadline.After(time.Now()) {
		t.Fatalf("overdue command: %+v %v", after, err)
	}
}

// Step 5c: a stream does not hand out again what it already sent on the
// same connection, so the delivery count stays a count of deliveries; the
// window still counts every unfinished command.
func TestPollExceptSkipsCommandsAlreadySentOnTheStream(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	for i := 1; i <= Window+2; i++ {
		ping(t, s, n, i)
	}
	first, _, err := s.PollExcept(testCtx(t), n, nil)
	if err != nil || len(first) != Window {
		t.Fatalf("first: %d %v", len(first), err)
	}
	var sent []string
	for _, c := range first {
		sent = append(sent, c.ID)
	}
	again, _, err := s.PollExcept(testCtx(t), n, sent)
	if err != nil || len(again) != 0 {
		t.Fatalf("already sent commands handed out again: %d %v", len(again), err)
	}
	if err := s.Ack(testCtx(t), n, Ack{CommandID: first[0].ID, Seq: 1, State: StateApplied}); err != nil {
		t.Fatal(err)
	}
	next, _, err := s.PollExcept(testCtx(t), n, sent)
	if err != nil || len(next) != 1 || next[0].Seq != Window+1 {
		t.Fatalf("after one ack: %+v %v", next, err)
	}
	list, _ := s.List(testCtx(t), n, 0, 1000)
	for _, c := range list[:Window] {
		if c.DeliveryCount != 1 {
			t.Fatalf("seq %d delivered %d times on one stream", c.Seq, c.DeliveryCount)
		}
	}
}

// Codex review of PR #26: a stream kept every command it ever sent. Open
// tells it which of them are still unfinished in the window (up to a
// blocked command), so it can keep only those.
func TestDeliveryListsTheOpenWindow(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, pool, "a", KindPing)
	var all []Command
	for i := 1; i <= Window+2; i++ {
		all = append(all, ping(t, s, n, i))
	}
	d, err := s.Deliver(testCtx(t), nil, n, nil)
	if err != nil || len(d.Open) != Window || d.Open[0] != all[0].ID || d.Open[Window-1] != all[Window-1].ID {
		t.Fatalf("open window: %v %v", d.Open, err)
	}
	if err := s.Ack(testCtx(t), n, Ack{CommandID: all[0].ID, Seq: 1, State: StateApplied}); err != nil {
		t.Fatal(err)
	}
	d, err = s.Deliver(testCtx(t), nil, n, []string{all[0].ID, all[1].ID})
	if err != nil || len(d.Open) != Window || d.Open[0] != all[1].ID || slices.Contains(d.Open, all[0].ID) {
		t.Fatalf("after an ack the finished command is still open: %v %v", d.Open, err)
	}
	// Delivery stops at a command of a kind the node no longer declares;
	// nothing after it is open.
	if err := s.SetKinds(testCtx(t), n, nil); err != nil {
		t.Fatal(err)
	}
	d, err = s.Deliver(testCtx(t), nil, n, nil)
	if err != nil || len(d.Open) != 0 || d.Blocked == nil || d.Blocked.Seq != 2 {
		t.Fatalf("blocked delivery: open %v blocked %+v %v", d.Open, d.Blocked, err)
	}
}
