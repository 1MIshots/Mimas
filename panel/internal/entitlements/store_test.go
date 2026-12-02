package entitlements

import (
	"context"
	"errors"
	"fmt"
	"math/rand/v2"
	"sort"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/schema"
)

// MIM-API-001, ADR-0011, ADR-0018: a duplicate or stale event never widens access.

func testCtx(t *testing.T) context.Context {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Minute)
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

func ptr[T any](v T) *T { return &v }

func event(id string, version int64, state string) Event {
	return Event{Integration: "billing", ExternalID: "sub-1", EventID: id, Version: version, UserHandle: "alice", State: state}
}

func TestFirstEventCreatesTheUserAndTheRight(t *testing.T) {
	s, pool := fixture(t)
	until := time.Now().Add(30 * 24 * time.Hour).UTC().Truncate(time.Microsecond)
	ev := event("e1", 1, StateActive)
	ev.ValidUntil, ev.QuotaBytes = &until, ptr(int64(10<<30))
	r, err := s.Apply(testCtx(t), ev)
	if err != nil || r.Event.Replay || r.Event.Outcome != OutcomeApplied || r.Event.EventID != "e1" || r.Event.Version != 1 {
		t.Fatalf("apply: %+v %v", r, err)
	}
	e := r.Current
	if e.Version != 1 || e.State != StateActive || e.Effective != StateActive || e.UserHandle != "alice" ||
		e.ValidUntil == nil || !e.ValidUntil.Equal(until) || e.QuotaBytes == nil || *e.QuotaBytes != 10<<30 {
		t.Fatalf("entitlement: %+v", e)
	}
	var source, integration string
	if err := pool.QueryRow(testCtx(t), `SELECT source, integration FROM mimas.entitlements WHERE id = $1`, e.ID).Scan(&source, &integration); err != nil ||
		source != "external" || integration != "billing" {
		t.Fatalf("stored as %s/%s: %v", source, integration, err)
	}
}

// A replay answers with two separate things: the outcome stored for the
// event (fixed forever) and the right as it is now (changed by later events).
func TestReplayReturnsTheStoredOutcomeAndTheCurrentRight(t *testing.T) {
	s, _ := fixture(t)
	first, err := s.Apply(testCtx(t), event("e1", 1, StateActive))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := s.Apply(testCtx(t), event("e2", 2, StateRevoked)); err != nil {
		t.Fatal(err)
	}
	again, err := s.Apply(testCtx(t), event("e1", 1, StateActive))
	if err != nil || !again.Event.Replay || again.Event.Outcome != OutcomeApplied || again.Event.Version != 1 ||
		again.Current.ID != first.Current.ID {
		t.Fatalf("replay: %+v %v", again, err)
	}
	if again.Current.State != StateRevoked || again.Current.Version != 2 {
		t.Fatalf("a replayed old event re-opened the right: %+v", again.Current)
	}
}

func TestSameEventIDWithADifferentRequestIsRefused(t *testing.T) {
	s, _ := fixture(t)
	if _, err := s.Apply(testCtx(t), event("e1", 1, StateSuspended)); err != nil {
		t.Fatal(err)
	}
	for _, changed := range []Event{event("e1", 1, StateActive), event("e1", 5, StateSuspended)} {
		if _, err := s.Apply(testCtx(t), changed); !errors.Is(err, ErrEventReused) {
			t.Fatalf("reused event id %+v: %v", changed, err)
		}
	}
	got, _ := s.Get(testCtx(t), "billing", "sub-1")
	if got.State != StateSuspended || got.Version != 1 {
		t.Fatalf("reused event id changed the right: %+v", got)
	}
}

func TestStaleEventNeverWidensAccess(t *testing.T) {
	s, _ := fixture(t)
	if _, err := s.Apply(testCtx(t), event("e5", 5, StateRevoked)); err != nil {
		t.Fatal(err)
	}
	later := ptr(time.Now().Add(365 * 24 * time.Hour))
	var staleEvents []Event
	for _, ev := range []Event{event("e4", 4, StateActive), event("e5b", 5, StateActive)} {
		ev.ValidUntil = later
		staleEvents = append(staleEvents, ev)
		r, err := s.Apply(testCtx(t), ev)
		if err != nil || r.Event.Outcome != OutcomeStale || r.Event.Replay || r.Current.Version != 5 || r.Current.State != StateRevoked {
			t.Fatalf("stale event v%d: %+v %v", ev.Version, r, err)
		}
	}
	// The right moves on; a replay still answers the stored outcome "stale",
	// with the right as it is now.
	if _, err := s.Apply(testCtx(t), event("e9", 9, StateSuspended)); err != nil {
		t.Fatal(err)
	}
	for _, ev := range staleEvents {
		r, err := s.Apply(testCtx(t), ev)
		if err != nil || r.Event.Outcome != OutcomeStale || !r.Event.Replay || r.Current.Version != 9 || r.Current.State != StateSuspended {
			t.Fatalf("replayed stale event v%d: %+v %v", ev.Version, r, err)
		}
	}
	got, _ := s.Get(testCtx(t), "billing", "sub-1")
	if got.Version != 9 || got.ValidUntil != nil {
		t.Fatalf("stale event changed the right: %+v", got)
	}
}

func TestNewerVersionReplacesTheWholeRight(t *testing.T) {
	s, _ := fixture(t)
	first := event("e1", 1, StateActive)
	first.QuotaBytes = ptr(int64(100))
	if _, err := s.Apply(testCtx(t), first); err != nil {
		t.Fatal(err)
	}
	until := time.Now().Add(time.Hour).UTC().Truncate(time.Microsecond)
	second := event("e2", 7, StateActive)
	second.ValidUntil = &until
	r, err := s.Apply(testCtx(t), second)
	if err != nil {
		t.Fatal(err)
	}
	e := r.Current
	if e.Version != 7 || e.QuotaBytes != nil || e.ValidUntil == nil || !e.ValidUntil.Equal(until) {
		t.Fatalf("newer version: %+v", e)
	}
}

func TestEffectiveStateFollowsTheValidityDate(t *testing.T) {
	s, pool := fixture(t)
	ev := event("e1", 1, StateActive)
	ev.ValidUntil = ptr(time.Now().Add(time.Hour))
	if _, err := s.Apply(testCtx(t), ev); err != nil {
		t.Fatal(err)
	}
	if _, err := pool.Exec(testCtx(t), `UPDATE mimas.entitlements SET valid_until = now() - interval '1 second'`); err != nil {
		t.Fatal(err)
	}
	got, _ := s.Get(testCtx(t), "billing", "sub-1")
	if got.State != StateActive || got.Effective != EffectiveExpired {
		t.Fatalf("expired right: %+v", got)
	}
	suspended := event("e2", 2, StateSuspended)
	suspended.ValidUntil = ptr(time.Now().Add(time.Hour))
	r, _ := s.Apply(testCtx(t), suspended)
	if r.Current.Effective != StateSuspended {
		t.Fatalf("suspended right: %+v", r.Current)
	}
}

func TestTheUserOfARightCannotChange(t *testing.T) {
	s, _ := fixture(t)
	if _, err := s.Apply(testCtx(t), event("e1", 1, StateActive)); err != nil {
		t.Fatal(err)
	}
	other := event("e2", 2, StateActive)
	other.UserHandle = "mallory"
	if r, err := s.Apply(testCtx(t), other); err != nil || r.Event.Outcome != OutcomeUserMismatch || r.Current.UserHandle != "alice" {
		t.Fatalf("user change: %+v %v", r, err)
	}
	if r, err := s.Apply(testCtx(t), other); err != nil || r.Event.Outcome != OutcomeUserMismatch || !r.Event.Replay {
		t.Fatalf("replayed user change: %+v %v", r, err)
	}
	got, _ := s.Get(testCtx(t), "billing", "sub-1")
	if got.UserHandle != "alice" || got.Version != 1 {
		t.Fatalf("right after a user change attempt: %+v", got)
	}
}

func TestIntegrationsAreIsolated(t *testing.T) {
	s, _ := fixture(t)
	if _, err := s.Apply(testCtx(t), event("e1", 3, StateActive)); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Get(testCtx(t), "crm", "sub-1"); !errors.Is(err, ErrNotFound) {
		t.Fatalf("another integration read the right: %v", err)
	}
	// The same external id and event id in another integration is another right.
	other := event("e1", 1, StateRevoked)
	other.Integration = "crm"
	if r, err := s.Apply(testCtx(t), other); err != nil || r.Event.Replay || r.Event.Outcome != OutcomeApplied {
		t.Fatalf("other integration: %+v %v", r, err)
	}
	got, _ := s.Get(testCtx(t), "billing", "sub-1")
	if got.State != StateActive || got.Version != 3 {
		t.Fatalf("another integration changed the right: %+v", got)
	}
	list, _, err := s.List(testCtx(t), "crm", 0, 100)
	if err != nil || len(list) != 1 || list[0].Integration != "crm" {
		t.Fatalf("list of another integration: %+v %v", list, err)
	}
}

func TestEventsAreValidated(t *testing.T) {
	s, _ := fixture(t)
	bad := []func(*Event){
		func(e *Event) { e.Integration = "" },
		func(e *Event) { e.ExternalID = "" },
		func(e *Event) { e.ExternalID = "a/b" },
		func(e *Event) { e.ExternalID = strings.Repeat("x", 129) },
		func(e *Event) { e.EventID = "" },
		func(e *Event) { e.EventID = "has space" },
		func(e *Event) { e.Version = 0 },
		func(e *Event) { e.Version = -1 },
		func(e *Event) { e.UserHandle = "Alice" },
		func(e *Event) { e.State = "enabled" },
		func(e *Event) { e.QuotaBytes = ptr(int64(-1)) },
	}
	for i, mutate := range bad {
		ev := event(fmt.Sprintf("e%d", i), 1, StateActive)
		mutate(&ev)
		if _, err := s.Apply(testCtx(t), ev); !errors.Is(err, ErrInvalid) {
			t.Fatalf("case %d %+v accepted: %v", i, ev, err)
		}
	}
	if list, _, _ := s.List(testCtx(t), "billing", 0, 100); len(list) != 0 {
		t.Fatalf("invalid events created rights: %+v", list)
	}
}

// Parallel delivery of shuffled versions with duplicates: the result is the
// highest version, and the applied versions, in the order they were applied,
// only ever grow.
func TestParallelShuffledDuplicatedDeliveryEndsAtTheHighestVersion(t *testing.T) {
	for round := range 3 {
		s, pool := fixture(t)
		const versions = 30
		var events []Event
		for v := int64(1); v <= versions; v++ {
			state := []string{StateActive, StateSuspended, StateRevoked}[v%3]
			ev := event(fmt.Sprintf("e%d", v), v, state)
			events = append(events, ev, ev) // every event is delivered twice
		}
		rng := rand.New(rand.NewPCG(uint64(round), 7))
		rng.Shuffle(len(events), func(i, j int) { events[i], events[j] = events[j], events[i] })
		var wg sync.WaitGroup
		start := make(chan struct{})
		for _, ev := range events {
			wg.Add(1)
			go func() {
				defer wg.Done()
				<-start
				if _, err := s.Apply(context.Background(), ev); err != nil {
					t.Errorf("v%d: %v", ev.Version, err)
				}
			}()
		}
		close(start)
		wg.Wait()
		got, err := s.Get(testCtx(t), "billing", "sub-1")
		want := []string{StateActive, StateSuspended, StateRevoked}[versions%3]
		if err != nil || got.Version != versions || got.State != want {
			t.Fatalf("round %d: final %+v %v", round, got, err)
		}
		rows, err := pool.Query(testCtx(t), `SELECT version FROM mimas.entitlement_events WHERE outcome = 'applied' ORDER BY applied_seq`)
		if err != nil {
			t.Fatal(err)
		}
		var applied []int64
		for rows.Next() {
			var v int64
			_ = rows.Scan(&v)
			applied = append(applied, v)
		}
		rows.Close()
		if !sort.SliceIsSorted(applied, func(i, j int) bool { return applied[i] < applied[j] }) || len(applied) == 0 || applied[len(applied)-1] != versions {
			t.Fatalf("round %d: applied versions in order %v", round, applied)
		}
		for i := 1; i < len(applied); i++ {
			if applied[i] == applied[i-1] {
				t.Fatalf("round %d: version %d applied twice", round, applied[i])
			}
		}
		var events64 int
		_ = pool.QueryRow(testCtx(t), `SELECT count(*) FROM mimas.entitlement_events`).Scan(&events64)
		if events64 != versions {
			t.Fatalf("round %d: %d event rows for %d distinct events", round, events64, versions)
		}
	}
}

// Parallel first events for one right. A surviving mutation showed that the
// first version of this test never raced: events of one new user queue on the
// insert of that user. Both users now exist beforehand, so all 16 events race
// to create the right; half name another user and are refused as
// user_mismatch. Exactly one right exists after it.
func TestParallelFirstEventsCreateOneRight(t *testing.T) {
	for round := range 5 {
		s, pool := fixture(t)
		if _, err := pool.Exec(testCtx(t), `INSERT INTO mimas.users (handle) VALUES ('alice'), ('bob')`); err != nil {
			t.Fatal(err)
		}
		var wg sync.WaitGroup
		start := make(chan struct{})
		for i := range 16 {
			wg.Add(1)
			go func() {
				defer wg.Done()
				<-start
				ev := event(fmt.Sprintf("e%d", i), int64(i+1), StateActive)
				if i%2 == 1 {
					ev.UserHandle = "bob"
				}
				if _, err := s.Apply(context.Background(), ev); err != nil {
					t.Errorf("round %d event %d: %v", round, i, err)
				}
			}()
		}
		close(start)
		wg.Wait()
		var rights int
		_ = pool.QueryRow(testCtx(t), `SELECT count(*) FROM mimas.entitlements`).Scan(&rights)
		if rights != 1 {
			t.Fatalf("round %d: %d rights from parallel first events", round, rights)
		}
		got, _ := s.Get(testCtx(t), "billing", "sub-1")
		var maxOwn int64
		for i := range 16 {
			if (i%2 == 1) == (got.UserHandle == "bob") {
				maxOwn = int64(i + 1)
			}
		}
		if got.Version != maxOwn {
			t.Fatalf("round %d: right of %s at version %d, want %d", round, got.UserHandle, got.Version, maxOwn)
		}
	}
}

func TestListReturnsChangesInOrderWithACursor(t *testing.T) {
	s, _ := fixture(t)
	for i := range 5 {
		ev := event(fmt.Sprintf("e%d", i), 1, StateActive)
		ev.ExternalID = fmt.Sprintf("sub-%d", i)
		if _, err := s.Apply(testCtx(t), ev); err != nil {
			t.Fatal(err)
		}
	}
	page, next, err := s.List(testCtx(t), "billing", 0, 3)
	if err != nil || len(page) != 3 || next != page[2].ChangeSeq {
		t.Fatalf("first page: %+v %d %v", page, next, err)
	}
	// A change to an early right moves it after the cursor.
	moved := event("e-move", 2, StateRevoked)
	moved.ExternalID = "sub-0"
	if _, err := s.Apply(testCtx(t), moved); err != nil {
		t.Fatal(err)
	}
	rest, last, err := s.List(testCtx(t), "billing", next, 10)
	if err != nil || len(rest) != 3 || rest[2].ExternalID != "sub-0" || rest[2].State != StateRevoked || last != rest[2].ChangeSeq {
		t.Fatalf("after the cursor: %+v %v", rest, err)
	}
	if empty, same, _ := s.List(testCtx(t), "billing", last, 10); len(empty) != 0 || same != last {
		t.Fatalf("past the end: %+v %d", empty, same)
	}
	for _, limit := range []int{0, -1, 501} {
		if _, _, err := s.List(testCtx(t), "billing", 0, limit); !errors.Is(err, ErrInvalid) {
			t.Fatalf("limit %d: %v", limit, err)
		}
	}
}

// The change list is a strict order: the database refuses two rights with
// one change number, so a reconciliation cursor never skips a change.
func TestNothingCanShareAChangeSequence(t *testing.T) {
	s, pool := fixture(t)
	for i, id := range []string{"sub-1", "sub-2"} {
		ev := event(fmt.Sprintf("e%d", i), 1, StateActive)
		ev.ExternalID = id
		if _, err := s.Apply(testCtx(t), ev); err != nil {
			t.Fatal(err)
		}
	}
	_, err := pool.Exec(testCtx(t), `UPDATE mimas.entitlements SET change_seq = (SELECT min(change_seq) FROM mimas.entitlements)`)
	if err == nil || !strings.Contains(err.Error(), "23505") {
		t.Fatalf("two rights with one change number: %v", err)
	}
}

// Owner review of ADR-0018: change numbers come from a sequence when a
// transaction writes, but transactions commit in any order. If a later
// number commits first and the panel reads it, its cursor moves past the
// earlier number, which then commits and is never listed: a lost change.
// The first writer is held at stage, a second writer (another right and
// user) runs, and the external panel reconciles in between and after.
func reconcileAcrossReorderedCommits(t *testing.T, stage string) {
	t.Helper()
	s, _ := fixture(t)
	held := make(chan struct{})
	release := make(chan struct{})
	var once sync.Once
	s.pause = func(ev Event, at string) {
		if ev.ExternalID == "sub-1" && at == stage {
			once.Do(func() { close(held) })
			<-release
		}
	}
	first := make(chan error, 1)
	go func() {
		_, err := s.Apply(context.Background(), event("e1", 1, StateActive))
		first <- err
	}()
	<-held
	second := make(chan error, 1)
	go func() {
		ev := event("e2", 1, StateActive)
		ev.ExternalID, ev.UserHandle = "sub-2", "bob"
		_, err := s.Apply(context.Background(), ev)
		second <- err
	}()
	select { // give the second writer time to commit if nothing orders it
	case err := <-second:
		second <- err
	case <-time.After(500 * time.Millisecond):
	}
	seen := map[string]bool{}
	page, cursor, err := s.List(testCtx(t), "billing", 0, 100)
	if err != nil {
		t.Fatal(err)
	}
	for _, e := range page {
		seen[e.ExternalID] = true
	}
	close(release)
	if err := <-first; err != nil {
		t.Fatal(err)
	}
	if err := <-second; err != nil {
		t.Fatal(err)
	}
	page, _, err = s.List(testCtx(t), "billing", cursor, 100)
	if err != nil {
		t.Fatal(err)
	}
	for _, e := range page {
		seen[e.ExternalID] = true
	}
	if !seen["sub-1"] || !seen["sub-2"] {
		t.Fatalf("reconciliation saw %v: a change committed behind the cursor was lost", seen)
	}
}

// The first writer has its change number and waits before commit.
func TestReconciliationLosesNoChangeWhenCommitsAreReordered(t *testing.T) {
	reconcileAcrossReorderedCommits(t, "written")
}

// A new right gets a provisional number when its row is inserted, before
// the change order lock; the number must be renewed under the lock.
func TestReconciliationLosesNoNewRightInsertedBeforeTheOrderLock(t *testing.T) {
	reconcileAcrossReorderedCommits(t, "before-order-lock")
}
