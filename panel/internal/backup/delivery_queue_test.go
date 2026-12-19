//go:build linux

package backup

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

type queueTestSender func(context.Context, PreparedDelivery) (TelegramReceipt, error)

func (f queueTestSender) Deliver(ctx context.Context, p PreparedDelivery) (TelegramReceipt, error) {
	return f(ctx, p)
}
func queueFixture() PreparedDelivery {
	p := telegramFixture()
	p.metadata.CreatedAt = p.metadata.CreatedAt.UTC()
	return p
}
func queueMetadataFixture() PreparedDelivery {
	p := telegramMetadataFixture()
	p.metadata.CreatedAt = p.metadata.CreatedAt.UTC()
	return p
}
func queueTestPolicy() QueuePolicy {
	return QueuePolicy{MaxAttempts: 3, BaseDelay: time.Minute, MaxDelay: 5 * time.Minute}
}
func queueTestNow() time.Time { return time.Date(2026, 12, 19, 18, 0, 0, 0, time.UTC) }
func queueTestPrivateDir(t *testing.T) string {
	t.Helper()
	dir := t.TempDir()
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	return dir
}
func queueTestOpen(t *testing.T, dir string) *DeliveryQueue {
	t.Helper()
	q, err := OpenDeliveryQueue(dir, queueTestPolicy())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = q.Close() })
	return q
}
func queueTestEntry(t *testing.T, q *DeliveryQueue) QueueEntry {
	t.Helper()
	e := q.Entries()
	if len(e) != 1 {
		t.Fatalf("entries: got %d want 1", len(e))
	}
	return e[0]
}
func queueTestEnqueue(t *testing.T, q *DeliveryQueue, p PreparedDelivery) QueueEntry {
	t.Helper()
	e, err := q.Enqueue(t.Context(), p)
	if err != nil {
		t.Fatal(err)
	}
	return e
}
func queueTestRun(t *testing.T, q *DeliveryQueue, now time.Time) []QueueEntry {
	t.Helper()
	e, err := q.RunDue(t.Context(), now)
	if err != nil {
		t.Fatal(err)
	}
	return e
}
func queueTestOK(_ context.Context, p PreparedDelivery) (TelegramReceipt, error) {
	return TelegramReceipt{MessageID: 123, Mode: p.Metadata().Mode}, nil
}
func queueTestActivate(t *testing.T, q *DeliveryQueue, s QueueSender) {
	t.Helper()
	if err := q.Activate(s); err != nil {
		t.Fatal(err)
	}
}

func TestDeliveryQueueStartsDisabledAndNeverCallsSenderFromOpen(t *testing.T) {
	q := queueTestOpen(t, queueTestPrivateDir(t))
	if _, err := q.RunDue(t.Context(), queueTestNow()); !errors.Is(err, ErrQueueDisabled) {
		t.Fatalf("disabled run: %v", err)
	}
	if len(q.Entries()) != 0 {
		t.Fatal("new queue not empty")
	}
	if err := q.Activate(nil); !errors.Is(err, ErrQueueConfiguration) {
		t.Fatalf("nil sender: %v", err)
	}
	queueTestActivate(t, q, queueTestSender(queueTestOK))
	if err := q.Activate(queueTestSender(queueTestOK)); err == nil {
		t.Fatal("sender silently replaced while active")
	}
}

func TestDeliveryQueueDeliversOnceAndDeduplicatesByCiphertextHash(t *testing.T) {
	q := queueTestOpen(t, queueTestPrivateDir(t))
	var calls int
	queueTestActivate(t, q, queueTestSender(func(ctx context.Context, p PreparedDelivery) (TelegramReceipt, error) {
		calls++
		return queueTestOK(ctx, p)
	}))
	p := queueFixture()
	initial := queueTestEnqueue(t, q, p)
	if initial.Status != QueuePending || initial.Attempts != 0 || !initial.NextAttemptAt.IsZero() {
		t.Fatalf("initial state: %+v", initial)
	}
	if got := queueTestEnqueue(t, q, p); !reflect.DeepEqual(got, initial) {
		t.Fatal("duplicate altered pending state")
	}
	now := queueTestNow()
	out := queueTestRun(t, q, now)
	if len(out) != 1 || calls != 1 {
		t.Fatalf("out=%d calls=%d", len(out), calls)
	}
	e := queueTestEntry(t, q)
	if e.Status != QueueDelivered || e.Attempts != 1 || e.MessageID != 123 || !e.LastAttemptAt.Equal(now) {
		t.Fatalf("delivered: %+v", e)
	}
	if got := queueTestEnqueue(t, q, p); !reflect.DeepEqual(got, e) {
		t.Fatal("terminal duplicate changed state")
	}
	queueTestRun(t, q, now.Add(24*time.Hour))
	if calls != 1 {
		t.Fatal("terminal entry was resent")
	}
}

func TestDeliveryQueueDedupConflictCannotReplaceGeneration(t *testing.T) {
	q := queueTestOpen(t, queueTestPrivateDir(t))
	queueTestActivate(t, q, queueTestSender(queueTestOK))
	p := queueFixture()
	before := queueTestEnqueue(t, q, p)
	changed := p
	changed.metadata.Name = strings.Replace(p.metadata.Name, "AAAAAAAAAAAAAAAAAAAAAAAAAA", "BAAAAAAAAAAAAAAAAAAAAAAAAA", 1)
	if _, err := q.Enqueue(t.Context(), changed); !errors.Is(err, ErrQueueConflict) {
		t.Fatalf("metadata conflict accepted: %v", err)
	}
	if got := queueTestEntry(t, q); !reflect.DeepEqual(got, before) {
		t.Fatal("conflict mutated queue")
	}
}

func TestDeliveryQueueRetryScheduleHonorsServerMinimumAndAttemptLimit(t *testing.T) {
	for _, hint := range []time.Duration{0, 10 * time.Minute} {
		t.Run(hint.String(), func(t *testing.T) {
			q := queueTestOpen(t, queueTestPrivateDir(t))
			var calls int
			queueTestActivate(t, q, queueTestSender(func(context.Context, PreparedDelivery) (TelegramReceipt, error) {
				calls++
				return TelegramReceipt{}, &TelegramError{Kind: "rate_limited", Retryable: true, RetryAfter: hint}
			}))
			p := queueFixture()
			queueTestEnqueue(t, q, p)
			now := queueTestNow()
			for attempt := 1; attempt <= 3; attempt++ {
				queueTestRun(t, q, now)
				e := queueTestEntry(t, q)
				if e.Attempts != attempt || calls != attempt {
					t.Fatalf("attempt count %+v calls %d", e, calls)
				}
				if attempt == 3 {
					if e.Status != QueueFailed {
						t.Fatalf("budget did not terminate: %+v", e)
					}
					break
				}
				delay := time.Minute * time.Duration(1<<(attempt-1))
				if hint > delay {
					delay = hint
				}
				if e.Status != QueuePending || e.NextAttemptAt.Before(now.Add(delay)) {
					t.Fatalf("retry too early: %+v", e)
				}
				queueTestRun(t, q, e.NextAttemptAt.Add(-time.Nanosecond))
				if calls != attempt {
					t.Fatal("retry before due")
				}
				now = e.NextAttemptAt
			}
			queueTestEnqueue(t, q, p)
			queueTestRun(t, q, now.Add(24*time.Hour))
			if calls != 3 {
				t.Fatal("exhausted budget reset by duplicate")
			}
		})
	}
}

func TestDeliveryQueueBackoffCapsLocalDelayButNotRetryAfter(t *testing.T) {
	policy := QueuePolicy{MaxAttempts: 6, BaseDelay: time.Minute, MaxDelay: 2 * time.Minute}
	q, err := OpenDeliveryQueue(queueTestPrivateDir(t), policy)
	if err != nil {
		t.Fatal(err)
	}
	defer q.Close()
	queueTestActivate(t, q, queueTestSender(func(context.Context, PreparedDelivery) (TelegramReceipt, error) {
		return TelegramReceipt{}, &TelegramError{Kind: "transport", Retryable: true}
	}))
	queueTestEnqueue(t, q, queueFixture())
	now := queueTestNow()
	for _, delay := range []time.Duration{time.Minute, 2 * time.Minute, 2 * time.Minute, 2 * time.Minute, 2 * time.Minute} {
		queueTestRun(t, q, now)
		e := queueTestEntry(t, q)
		if e.NextAttemptAt.Before(now.Add(delay)) || e.NextAttemptAt.After(now.Add(delay+time.Second)) {
			t.Fatalf("backoff got %v want %v", e.NextAttemptAt.Sub(now), delay)
		}
		now = e.NextAttemptAt
	}
	queueTestRun(t, q, now)
	if queueTestEntry(t, q).Status != QueueFailed {
		t.Fatal("backoff never exhausted")
	}
}

func TestDeliveryQueuePermanentDestinationFailuresNeverRetry(t *testing.T) {
	for _, kind := range []string{"configuration", "chat", "migration", "redirect", "source"} {
		t.Run(kind, func(t *testing.T) {
			q := queueTestOpen(t, queueTestPrivateDir(t))
			var calls int
			queueTestActivate(t, q, queueTestSender(func(context.Context, PreparedDelivery) (TelegramReceipt, error) {
				calls++
				return TelegramReceipt{}, &TelegramError{Kind: kind, Retryable: true, RetryAfter: time.Minute}
			}))
			queueTestEnqueue(t, q, queueFixture())
			queueTestRun(t, q, queueTestNow())
			if queueTestEntry(t, q).Status != QueueFailed {
				t.Fatal("permanent destination failure pending")
			}
			queueTestRun(t, q, queueTestNow().Add(time.Hour))
			if calls != 1 {
				t.Fatal("permanent error retried")
			}
		})
	}
}

func TestDeliveryQueueLostResponseMayDuplicateButKeepsHashAndBudget(t *testing.T) {
	q := queueTestOpen(t, queueTestPrivateDir(t))
	var seen []DeliveryMetadata
	queueTestActivate(t, q, queueTestSender(func(ctx context.Context, p PreparedDelivery) (TelegramReceipt, error) {
		seen = append(seen, p.Metadata())
		if len(seen) == 1 {
			return TelegramReceipt{}, &TelegramError{Kind: "timeout", Retryable: true}
		}
		return queueTestOK(ctx, p)
	}))
	p := queueFixture()
	queueTestEnqueue(t, q, p)
	queueTestRun(t, q, queueTestNow())
	queueTestRun(t, q, queueTestEntry(t, q).NextAttemptAt)
	if len(seen) != 2 || seen[0] != p.Metadata() || seen[1] != p.Metadata() || queueTestEntry(t, q).Attempts != 2 || queueTestEntry(t, q).Status != QueueDelivered {
		t.Fatal("ambiguous retry changed identity/budget")
	}
}

func TestDeliveryQueueMetadataOnlyHasDistinctTerminalState(t *testing.T) {
	q := queueTestOpen(t, queueTestPrivateDir(t))
	var mode DeliveryMode
	queueTestActivate(t, q, queueTestSender(func(ctx context.Context, p PreparedDelivery) (TelegramReceipt, error) {
		mode = p.Metadata().Mode
		if _, ok := p.Archive(); ok {
			t.Fatal("metadata-only payload has bytes")
		}
		return queueTestOK(ctx, p)
	}))
	queueTestEnqueue(t, q, queueMetadataFixture())
	queueTestRun(t, q, queueTestNow())
	e := queueTestEntry(t, q)
	if mode != DeliveryMetadataOnly || e.Status != QueueMetadataOnly || e.Attempts != 1 {
		t.Fatalf("metadata state: %+v", e)
	}
}

func TestDeliveryQueueInvalidReceiptCannotBecomeDelivered(t *testing.T) {
	for _, receipt := range []TelegramReceipt{{}, {MessageID: 1, Mode: DeliveryMetadataOnly}, {MessageID: -1, Mode: DeliveryArchive}} {
		t.Run(fmt.Sprint(receipt), func(t *testing.T) {
			q := queueTestOpen(t, queueTestPrivateDir(t))
			queueTestActivate(t, q, queueTestSender(func(context.Context, PreparedDelivery) (TelegramReceipt, error) { return receipt, nil }))
			queueTestEnqueue(t, q, queueFixture())
			queueTestRun(t, q, queueTestNow())
			e := queueTestEntry(t, q)
			if e.Status == QueueDelivered || e.Status == QueueMetadataOnly {
				t.Fatal("invalid receipt counted as delivered")
			}
		})
	}
}

func TestDeliveryQueueReopenSuspendsPendingUntilExplicitSnapshotReauthorization(t *testing.T) {
	dir := queueTestPrivateDir(t)
	q := queueTestOpen(t, dir)
	var calls int
	sender := queueTestSender(func(context.Context, PreparedDelivery) (TelegramReceipt, error) {
		calls++
		return TelegramReceipt{}, &TelegramError{Kind: "transport", Retryable: true}
	})
	queueTestActivate(t, q, sender)
	p := queueFixture()
	queueTestEnqueue(t, q, p)
	queueTestRun(t, q, queueTestNow())
	before := queueTestEntry(t, q)
	if err := q.Close(); err != nil {
		t.Fatal(err)
	}
	q2 := queueTestOpen(t, dir)
	e := queueTestEntry(t, q2)
	if e.Status != QueueSuspended || e.Attempts != before.Attempts || !e.NextAttemptAt.Equal(before.NextAttemptAt) {
		t.Fatalf("restore not suspended/preserved: %+v", e)
	}
	if _, err := q2.RunDue(t.Context(), queueTestNow().Add(time.Hour)); !errors.Is(err, ErrQueueDisabled) {
		t.Fatalf("restored run: %v", err)
	}
	queueTestActivate(t, q2, sender)
	queueTestRun(t, q2, queueTestNow().Add(time.Hour))
	if calls != 1 {
		t.Fatal("activation revived restored queue")
	}
	queueTestEnqueue(t, q2, p)
	if e := queueTestEntry(t, q2); e.Attempts != before.Attempts || !e.NextAttemptAt.Equal(before.NextAttemptAt) {
		t.Fatal("reauthorization reset attempt schedule")
	}
	queueTestRun(t, q2, before.NextAttemptAt)
	if calls != 2 || queueTestEntry(t, q2).Attempts != 2 {
		t.Fatal("explicit snapshot did not resume retained budget")
	}
}

func TestDeliveryQueueDeliveredAndFailedRemainTerminalAcrossReopen(t *testing.T) {
	for _, fail := range []bool{false, true} {
		t.Run(fmt.Sprint(fail), func(t *testing.T) {
			dir := queueTestPrivateDir(t)
			q := queueTestOpen(t, dir)
			var calls int
			sender := queueTestSender(func(ctx context.Context, p PreparedDelivery) (TelegramReceipt, error) {
				calls++
				if fail {
					return TelegramReceipt{}, &TelegramError{Kind: "chat"}
				}
				return queueTestOK(ctx, p)
			})
			queueTestActivate(t, q, sender)
			p := queueFixture()
			queueTestEnqueue(t, q, p)
			queueTestRun(t, q, queueTestNow())
			before := queueTestEntry(t, q)
			q.Close()
			q2 := queueTestOpen(t, dir)
			queueTestActivate(t, q2, sender)
			queueTestEnqueue(t, q2, p)
			queueTestRun(t, q2, queueTestNow().Add(time.Hour))
			if calls != 1 || !reflect.DeepEqual(before, queueTestEntry(t, q2)) {
				t.Fatal("terminal row replayed/reset on restart")
			}
		})
	}
}

func TestDeliveryQueueDisableDoesNotAllowNewSenderToReplayPending(t *testing.T) {
	q := queueTestOpen(t, queueTestPrivateDir(t))
	var calls atomic.Int64
	sender := queueTestSender(func(ctx context.Context, p PreparedDelivery) (TelegramReceipt, error) {
		calls.Add(1)
		return queueTestOK(ctx, p)
	})
	queueTestActivate(t, q, sender)
	p := queueFixture()
	queueTestEnqueue(t, q, p)
	if err := q.Disable(); err != nil {
		t.Fatal(err)
	}
	queueTestActivate(t, q, sender)
	queueTestRun(t, q, queueTestNow())
	if calls.Load() != 0 {
		t.Fatal("replacement sender replayed old pending data")
	}
	queueTestEnqueue(t, q, p)
	queueTestRun(t, q, queueTestNow())
	if calls.Load() != 1 {
		t.Fatal("explicit snapshot not allowed after activation")
	}
}

func TestDeliveryQueueConcurrentRunDueClaimsEachEntryOnce(t *testing.T) {
	q := queueTestOpen(t, queueTestPrivateDir(t))
	var calls atomic.Int64
	queueTestActivate(t, q, queueTestSender(func(ctx context.Context, p PreparedDelivery) (TelegramReceipt, error) {
		calls.Add(1)
		return queueTestOK(ctx, p)
	}))
	queueTestEnqueue(t, q, queueFixture())
	var wg sync.WaitGroup
	errs := make(chan error, 20)
	for range 20 {
		wg.Add(1)
		go func() { defer wg.Done(); _, err := q.RunDue(t.Context(), queueTestNow()); errs <- err }()
	}
	wg.Wait()
	close(errs)
	for err := range errs {
		if err != nil && !errors.Is(err, ErrQueueBusy) {
			t.Fatal(err)
		}
	}
	if calls.Load() != 1 || queueTestEntry(t, q).Attempts != 1 {
		t.Fatal("concurrent workers duplicated one claim")
	}
}

func TestDeliveryQueueOneDurableOwnerAndReleaseOnClose(t *testing.T) {
	dir := queueTestPrivateDir(t)
	q := queueTestOpen(t, dir)
	if other, err := OpenDeliveryQueue(dir, queueTestPolicy()); err == nil {
		other.Close()
		t.Fatal("two owners opened one ledger")
	}
	if err := q.Close(); err != nil {
		t.Fatal(err)
	}
	q2 := queueTestOpen(t, dir)
	if _, err := q.RunDue(t.Context(), queueTestNow()); !errors.Is(err, ErrQueueClosed) {
		t.Fatalf("closed queue run: %v", err)
	}
	if err := q2.Activate(queueTestSender(queueTestOK)); err != nil {
		t.Fatal(err)
	}
}

func TestDeliveryQueueDurableClaimBeforeSendingAndCrashCopyStaysDisabled(t *testing.T) {
	dir := queueTestPrivateDir(t)
	restored := queueTestPrivateDir(t)
	q := queueTestOpen(t, dir)
	p := queueFixture()
	queueTestActivate(t, q, queueTestSender(func(ctx context.Context, p PreparedDelivery) (TelegramReceipt, error) {
		raw, err := os.ReadFile(filepath.Join(dir, "queue-state.json"))
		if err != nil {
			t.Fatal(err)
		}
		if !bytes.Contains(raw, []byte(`"sending"`)) {
			t.Fatal("attempt was not durable before sender")
		}
		if err := os.WriteFile(filepath.Join(restored, "queue-state.json"), raw, 0600); err != nil {
			t.Fatal(err)
		}
		return queueTestOK(ctx, p)
	}))
	queueTestEnqueue(t, q, p)
	queueTestRun(t, q, queueTestNow())
	q2 := queueTestOpen(t, restored)
	e := queueTestEntry(t, q2)
	if e.Status != QueueSuspended || e.Attempts != 1 {
		t.Fatalf("crash-copy state: %+v", e)
	}
	var calls int
	queueTestActivate(t, q2, queueTestSender(func(ctx context.Context, p PreparedDelivery) (TelegramReceipt, error) {
		calls++
		return queueTestOK(ctx, p)
	}))
	queueTestRun(t, q2, queueTestNow().Add(time.Hour))
	if calls != 0 {
		t.Fatal("crash copy resent without fresh snapshot")
	}
}

func TestDeliveryQueueCorruptLedgerFailsClosed(t *testing.T) {
	for _, raw := range []string{"", "{", "null", "[]", `{"version":999}`, "{}", `{} {}`} {
		t.Run(fmt.Sprintf("%q", raw), func(t *testing.T) {
			dir := queueTestPrivateDir(t)
			if err := os.WriteFile(filepath.Join(dir, "queue-state.json"), []byte(raw), 0600); err != nil {
				t.Fatal(err)
			}
			q, err := OpenDeliveryQueue(dir, queueTestPolicy())
			if err == nil {
				q.Close()
				t.Fatal("corrupt ledger accepted")
			}
			if !errors.Is(err, ErrQueueStore) {
				t.Fatalf("wrong corrupt-store error: %v", err)
			}
		})
	}
}

func TestDeliveryQueueStoreFailureStopsBeforeCallingSender(t *testing.T) {
	dir := queueTestPrivateDir(t)
	q := queueTestOpen(t, dir)
	var calls int
	queueTestActivate(t, q, queueTestSender(func(ctx context.Context, p PreparedDelivery) (TelegramReceipt, error) {
		calls++
		return queueTestOK(ctx, p)
	}))
	queueTestEnqueue(t, q, queueFixture())
	if err := os.Chmod(dir, 0500); err != nil {
		t.Fatal(err)
	}
	defer os.Chmod(dir, 0700)
	if _, err := q.RunDue(t.Context(), queueTestNow()); !errors.Is(err, ErrQueueStore) {
		t.Fatalf("store failure result: %v", err)
	}
	if calls != 0 {
		t.Fatal("sender ran before durable attempt write")
	}
	if _, err := q.RunDue(t.Context(), queueTestNow().Add(time.Hour)); err == nil {
		t.Fatal("store-failed queue remained active")
	}
}

func TestDeliveryQueuePersistsNoSecretErrorOrArchiveBytes(t *testing.T) {
	const marker = "PRIVATE_TOKEN_PATH_AND_CIPHERTEXT_MARKER"
	for _, senderErr := range []error{errors.New(marker), &TelegramError{Kind: marker, Retryable: true}} {
		t.Run(fmt.Sprintf("%T", senderErr), func(t *testing.T) {
			dir := queueTestPrivateDir(t)
			q := queueTestOpen(t, dir)
			queueTestActivate(t, q, queueTestSender(func(context.Context, PreparedDelivery) (TelegramReceipt, error) { return TelegramReceipt{}, senderErr }))
			p := queueFixture()
			queueTestEnqueue(t, q, p)
			queueTestRun(t, q, queueTestNow())
			raw, err := os.ReadFile(filepath.Join(dir, "queue-state.json"))
			if err != nil {
				t.Fatal(err)
			}
			if bytes.Contains(raw, []byte(marker)) || bytes.Contains(raw, p.ciphertext) || strings.Contains(fmt.Sprint(queueTestEntry(t, q)), marker) {
				t.Fatal("ledger leaked caller error/source bytes")
			}
			files, err := os.ReadDir(dir)
			if err != nil {
				t.Fatal(err)
			}
			for _, f := range files {
				if f.Name() != "queue-state.json" && f.Name() != "queue.lock" {
					t.Fatalf("unexpected persisted source file %s", f.Name())
				}
			}
		})
	}
}

func TestDeliveryQueueFailureDoesNotTouchPublishedArchive(t *testing.T) {
	data := []byte("synthetic immutable encrypted fixture")
	published := testDeliveryBytes(t, data)
	prepared, err := published.PrepareDelivery(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	q := queueTestOpen(t, queueTestPrivateDir(t))
	queueTestActivate(t, q, queueTestSender(func(_ context.Context, p PreparedDelivery) (TelegramReceipt, error) {
		r, ok := p.Archive()
		if !ok {
			t.Fatal("lost archive")
		}
		b, err := io.ReadAll(r)
		if err != nil || !bytes.Equal(b, data) {
			t.Fatal("changed ciphertext")
		}
		return TelegramReceipt{}, &TelegramError{Kind: "transport", Retryable: true}
	}))
	queueTestEnqueue(t, q, prepared)
	queueTestRun(t, q, queueTestNow())
	after, err := os.ReadFile(published.Path)
	if err != nil || !bytes.Equal(after, data) {
		t.Fatal("queue failure altered published archive")
	}
	if prepared.Metadata().SHA256 != published.SHA256 {
		t.Fatal("queue changed original digest")
	}
}

func TestDeliveryQueueCanceledRunDoesNotConsumeAttempt(t *testing.T) {
	q := queueTestOpen(t, queueTestPrivateDir(t))
	var calls int
	queueTestActivate(t, q, queueTestSender(func(ctx context.Context, p PreparedDelivery) (TelegramReceipt, error) {
		calls++
		return queueTestOK(ctx, p)
	}))
	queueTestEnqueue(t, q, queueFixture())
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := q.RunDue(ctx, queueTestNow()); err == nil {
		t.Fatal("cancelled call accepted")
	}
	if calls != 0 || queueTestEntry(t, q).Attempts != 0 {
		t.Fatal("cancelled call consumed attempt")
	}
}

func TestDeliveryQueueRejectsInvalidPolicyAndPreparedSource(t *testing.T) {
	for _, policy := range []QueuePolicy{{}, {MaxAttempts: 11, BaseDelay: time.Second, MaxDelay: time.Second}, {MaxAttempts: 1, BaseDelay: 0, MaxDelay: time.Second}, {MaxAttempts: 1, BaseDelay: time.Second, MaxDelay: time.Millisecond}} {
		t.Run(fmt.Sprint(policy), func(t *testing.T) {
			q, err := OpenDeliveryQueue(queueTestPrivateDir(t), policy)
			if err == nil {
				q.Close()
				t.Fatal("invalid policy accepted")
			}
			if !errors.Is(err, ErrQueueConfiguration) {
				t.Fatalf("policy error: %v", err)
			}
		})
	}
	q := queueTestOpen(t, queueTestPrivateDir(t))
	queueTestActivate(t, q, queueTestSender(queueTestOK))
	for _, p := range []PreparedDelivery{{}, func() PreparedDelivery { p := queueFixture(); p.metadata.SHA256 = strings.Repeat("0", 64); return p }()} {
		if _, err := q.Enqueue(t.Context(), p); !errors.Is(err, ErrQueueSource) {
			t.Fatalf("invalid source accepted: %v", err)
		}
	}
	if len(q.Entries()) != 0 {
		t.Fatal("invalid source persisted")
	}
}

func TestDeliveryQueueEntriesAreIndependentSnapshots(t *testing.T) {
	q := queueTestOpen(t, queueTestPrivateDir(t))
	queueTestActivate(t, q, queueTestSender(queueTestOK))
	queueTestEnqueue(t, q, queueFixture())
	before := queueTestEntry(t, q)
	e := q.Entries()
	e[0].Attempts = 99
	e[0].Status = QueueDelivered
	e[0].Metadata.SHA256 = "tampered"
	if !reflect.DeepEqual(queueTestEntry(t, q), before) {
		t.Fatal("Entries returned mutable queue storage")
	}
}

func queueDifferentSnapshot(i int) PreparedDelivery {
	p := queueFixture()
	p.ciphertext = []byte(fmt.Sprintf("synthetic ciphertext generation %d", i))
	p.metadata.Size = int64(len(p.ciphertext))
	sum := sha256.Sum256(p.ciphertext)
	p.metadata.SHA256 = hex.EncodeToString(sum[:])
	return p
}

func TestDeliveryQueueRateLimitStopsBatchAndSurvivesRestart(t *testing.T) {
	for _, maxAttempts := range []int{1, 3} {
		t.Run(fmt.Sprint(maxAttempts), func(t *testing.T) {
			dir := queueTestPrivateDir(t)
			policy := queueTestPolicy()
			policy.MaxAttempts = maxAttempts
			q, err := OpenDeliveryQueue(dir, policy)
			if err != nil {
				t.Fatal(err)
			}
			t.Cleanup(func() { q.Close() })
			var calls int
			sender := queueTestSender(func(context.Context, PreparedDelivery) (TelegramReceipt, error) {
				calls++
				return TelegramReceipt{}, &TelegramError{Kind: "rate_limited", Retryable: true, RetryAfter: 10 * time.Minute}
			})
			queueTestActivate(t, q, sender)
			p1, p2 := queueDifferentSnapshot(1), queueDifferentSnapshot(2)
			queueTestEnqueue(t, q, p1)
			queueTestEnqueue(t, q, p2)
			now := queueTestNow()
			queueTestRun(t, q, now)
			if calls != 1 {
				t.Fatal("rate limit did not stop batch before another generation")
			}
			totalAttempts := 0
			for _, e := range q.Entries() {
				totalAttempts += e.Attempts
			}
			if totalAttempts != 1 {
				t.Fatal("batch consumed extra attempt")
			}
			queueTestRun(t, q, now.Add(9*time.Minute))
			if calls != 1 {
				t.Fatal("global rate limit ignored")
			}
			if err := q.Close(); err != nil {
				t.Fatal(err)
			}
			q2, err := OpenDeliveryQueue(dir, policy)
			if err != nil {
				t.Fatal(err)
			}
			defer q2.Close()
			queueTestActivate(t, q2, sender)
			queueTestEnqueue(t, q2, p1)
			queueTestEnqueue(t, q2, p2)
			queueTestRun(t, q2, now.Add(9*time.Minute))
			if calls != 1 {
				t.Fatal("restart/activation reset global cooldown")
			}
			queueTestRun(t, q2, now.Add(11*time.Minute))
			if calls != 2 {
				t.Fatal("eligible restored queue never resumed")
			}
		})
	}
}

func TestDeliveryQueuePostSendStoreFailureLeavesDurableAmbiguousClaim(t *testing.T) {
	dir := queueTestPrivateDir(t)
	q := queueTestOpen(t, dir)
	p := queueFixture()
	var calls int
	queueTestActivate(t, q, queueTestSender(func(ctx context.Context, p PreparedDelivery) (TelegramReceipt, error) {
		calls++
		if err := os.Chmod(dir, 0500); err != nil {
			t.Fatal(err)
		}
		return queueTestOK(ctx, p)
	}))
	queueTestEnqueue(t, q, p)
	_, err := q.RunDue(t.Context(), queueTestNow())
	if !errors.Is(err, ErrQueueStore) || calls != 1 {
		t.Fatalf("post-send store failure: %v calls=%d", err, calls)
	}
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	if _, err := q.RunDue(t.Context(), queueTestNow().Add(time.Hour)); !errors.Is(err, ErrQueueStore) {
		t.Fatal("store-broken queue resumed sending")
	}
	q.Close()
	q2 := queueTestOpen(t, dir)
	e := queueTestEntry(t, q2)
	if e.Status != QueueSuspended || e.Attempts != 1 || e.MessageID != 0 {
		t.Fatalf("lost durable result not ambiguous: %+v", e)
	}
	queueTestActivate(t, q2, queueTestSender(func(ctx context.Context, p PreparedDelivery) (TelegramReceipt, error) {
		calls++
		return queueTestOK(ctx, p)
	}))
	queueTestRun(t, q2, queueTestNow().Add(time.Hour))
	if calls != 1 {
		t.Fatal("ambiguous claim replayed without explicit snapshot")
	}
	queueTestEnqueue(t, q2, p)
	queueTestRun(t, q2, queueTestNow().Add(time.Hour))
	if calls != 2 || queueTestEntry(t, q2).Attempts != 2 {
		t.Fatal("explicit ambiguous retry lost budget")
	}
}

func TestDeliveryQueueDirectoryReplacementAndLockReplacementFailClosed(t *testing.T) {
	for _, replace := range []string{"directory", "lock"} {
		t.Run(replace, func(t *testing.T) {
			dir := queueTestPrivateDir(t)
			q := queueTestOpen(t, dir)
			var calls int
			queueTestActivate(t, q, queueTestSender(func(ctx context.Context, p PreparedDelivery) (TelegramReceipt, error) {
				calls++
				return queueTestOK(ctx, p)
			}))
			queueTestEnqueue(t, q, queueFixture())
			if replace == "directory" {
				if err := os.Rename(dir, dir+"-moved"); err != nil {
					t.Fatal(err)
				}
				t.Cleanup(func() { os.RemoveAll(dir + "-moved") })
				if err := os.Mkdir(dir, 0700); err != nil {
					t.Fatal(err)
				}
			} else {
				if err := os.Rename(filepath.Join(dir, "queue.lock"), filepath.Join(dir, "previous-lock")); err != nil {
					t.Fatal(err)
				}
				if err := os.WriteFile(filepath.Join(dir, "queue.lock"), nil, 0600); err != nil {
					t.Fatal(err)
				}
			}
			if _, err := q.RunDue(t.Context(), queueTestNow()); !errors.Is(err, ErrQueueStore) {
				t.Fatalf("replaced %s not rejected: %v", replace, err)
			}
			if calls != 0 {
				t.Fatal("replacement allowed send")
			}
		})
	}
}

func TestDeliveryQueueRejectsUnsafeDirectoryAndFilePermissions(t *testing.T) {
	for _, which := range []string{"directory", "ledger", "lock"} {
		t.Run(which, func(t *testing.T) {
			dir := queueTestPrivateDir(t)
			switch which {
			case "directory":
				if err := os.Chmod(dir, 0755); err != nil {
					t.Fatal(err)
				}
			case "ledger":
				if err := os.WriteFile(filepath.Join(dir, "queue-state.json"), []byte(`{"version":1,"entries":[]}`), 0644); err != nil {
					t.Fatal(err)
				}
			case "lock":
				if err := os.WriteFile(filepath.Join(dir, "queue.lock"), nil, 0644); err != nil {
					t.Fatal(err)
				}
			}
			q, err := OpenDeliveryQueue(dir, queueTestPolicy())
			if err == nil {
				q.Close()
				t.Fatal("unsafe permissions accepted")
			}
			if !errors.Is(err, ErrQueueStore) {
				t.Fatalf("unsafe store: %v", err)
			}
		})
	}
}

func TestDeliveryQueueSymlinkedStoreFilesDoNotFollowExternalPaths(t *testing.T) {
	for _, name := range []string{"queue-state.json", "queue.lock"} {
		t.Run(name, func(t *testing.T) {
			dir := queueTestPrivateDir(t)
			external := filepath.Join(queueTestPrivateDir(t), "synthetic-external-file")
			want := []byte(`{"version":1,"entries":[]}`)
			if err := os.WriteFile(external, want, 0600); err != nil {
				t.Fatal(err)
			}
			if err := os.Symlink(external, filepath.Join(dir, name)); err != nil {
				t.Fatal(err)
			}
			q, err := OpenDeliveryQueue(dir, queueTestPolicy())
			if err == nil {
				q.Close()
				t.Fatal("symlinked ledger/lock accepted")
			}
			got, err := os.ReadFile(external)
			if err != nil || !bytes.Equal(got, want) {
				t.Fatal("external symlink target changed")
			}
		})
	}
}

func TestDeliveryQueueRejectsMalformedPersistedEntriesAndDuplicates(t *testing.T) {
	sourceDir := queueTestPrivateDir(t)
	q := queueTestOpen(t, sourceDir)
	queueTestActivate(t, q, queueTestSender(queueTestOK))
	queueTestEnqueue(t, q, queueFixture())
	q.Close()
	raw, err := os.ReadFile(filepath.Join(sourceDir, "queue-state.json"))
	if err != nil {
		t.Fatal(err)
	}
	tests := []struct {
		name  string
		alter func(*queueLedger)
	}{
		{"unsupported schema", func(l *queueLedger) { l.Version = 2 }},
		{"duplicate hash", func(l *queueLedger) { l.Entries = append(l.Entries, l.Entries[0]) }},
		{"negative attempts", func(l *queueLedger) { l.Entries[0].Attempts = -1 }},
		{"over hard attempt cap", func(l *queueLedger) { l.Entries[0].Attempts = 11 }},
		{"invalid digest", func(l *queueLedger) { l.Entries[0].Metadata.SHA256 = "not-a-digest" }},
		{"unknown state", func(l *queueLedger) { l.Entries[0].Status = "mystery" }},
		{"unsafe outcome", func(l *queueLedger) { l.Entries[0].Outcome = "PRIVATE_CALLER_ERROR" }},
		{"invalid filename", func(l *queueLedger) { l.Entries[0].Metadata.Name = "/private/server/path" }},
		{"archive exceeds file limit", func(l *queueLedger) { l.Entries[0].Metadata.Size = DeliveryMaxBytes + 1 }},
		{"wrong metadata-only size", func(l *queueLedger) { l.Entries[0].Metadata.Mode = DeliveryMetadataOnly }},
		{"delivered without receipt", func(l *queueLedger) { l.Entries[0].Status = QueueDelivered }},
		{"pending with receipt", func(l *queueLedger) { l.Entries[0].Status = QueuePending; l.Entries[0].MessageID = 12 }},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			var ledger queueLedger
			if err := json.Unmarshal(raw, &ledger); err != nil {
				t.Fatal(err)
			}
			test.alter(&ledger)
			altered, err := json.Marshal(ledger)
			if err != nil {
				t.Fatal(err)
			}
			dir := queueTestPrivateDir(t)
			if err := os.WriteFile(filepath.Join(dir, "queue-state.json"), altered, 0600); err != nil {
				t.Fatal(err)
			}
			opened, err := OpenDeliveryQueue(dir, queueTestPolicy())
			if err == nil {
				opened.Close()
				t.Fatal("malformed row accepted")
			}
			if !errors.Is(err, ErrQueueStore) {
				t.Fatalf("store validation: %v", err)
			}
		})
	}
}

func TestDeliveryQueueBoundedSnapshotCapacityAndTerminalRelease(t *testing.T) {
	q := queueTestOpen(t, queueTestPrivateDir(t))
	queueTestActivate(t, q, queueTestSender(queueTestOK))
	for i := range queueSnapshotLimit {
		queueTestEnqueue(t, q, queueDifferentSnapshot(i))
	}
	before := len(q.Entries())
	if _, err := q.Enqueue(t.Context(), queueDifferentSnapshot(queueSnapshotLimit)); !errors.Is(err, ErrQueueCapacity) {
		t.Fatalf("snapshot cap: %v", err)
	}
	if len(q.Entries()) != before {
		t.Fatal("capacity denial altered ledger")
	}
	queueTestRun(t, q, queueTestNow())
	if _, err := q.Enqueue(t.Context(), queueDifferentSnapshot(queueSnapshotLimit)); err != nil {
		t.Fatalf("terminal snapshots did not release bounded memory: %v", err)
	}
}

func TestDeliveryQueueExhaustionFlagDistinguishesPermanentAndBudgetFailures(t *testing.T) {
	for _, kind := range []string{"transport", "chat"} {
		t.Run(kind, func(t *testing.T) {
			dir := queueTestPrivateDir(t)
			policy := queueTestPolicy()
			policy.MaxAttempts = 1
			q, err := OpenDeliveryQueue(dir, policy)
			if err != nil {
				t.Fatal(err)
			}
			defer q.Close()
			queueTestActivate(t, q, queueTestSender(func(context.Context, PreparedDelivery) (TelegramReceipt, error) {
				return TelegramReceipt{}, &TelegramError{Kind: kind, Retryable: true}
			}))
			queueTestEnqueue(t, q, queueFixture())
			queueTestRun(t, q, queueTestNow())
			e := queueTestEntry(t, q)
			if e.Status != QueueFailed || e.Exhausted != (kind == "transport") || e.Outcome != kind {
				t.Fatalf("failure classification: %+v", e)
			}
		})
	}
}

func TestDeliveryQueueNilAndCanceledInputsNeverReachSender(t *testing.T) {
	var nilQ *DeliveryQueue
	if _, err := nilQ.RunDue(t.Context(), queueTestNow()); !errors.Is(err, ErrQueueClosed) {
		t.Fatal("nil queue not closed")
	}
	if _, err := nilQ.Enqueue(t.Context(), queueFixture()); !errors.Is(err, ErrQueueClosed) {
		t.Fatal("nil enqueue not closed")
	}
	q := queueTestOpen(t, queueTestPrivateDir(t))
	var nilSender queueTestSender
	if err := q.Activate(nilSender); !errors.Is(err, ErrQueueConfiguration) {
		t.Fatalf("typed nil sender: %v", err)
	}
	var calls int
	queueTestActivate(t, q, queueTestSender(func(ctx context.Context, p PreparedDelivery) (TelegramReceipt, error) {
		calls++
		return queueTestOK(ctx, p)
	}))
	if _, err := q.Enqueue(nil, queueFixture()); !errors.Is(err, ErrQueueConfiguration) {
		t.Fatal("nil enqueue ctx accepted")
	}
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := q.Enqueue(ctx, queueFixture()); err == nil {
		t.Fatal("canceled enqueue accepted")
	}
	queueTestEnqueue(t, q, queueFixture())
	for _, input := range []struct {
		ctx context.Context
		now time.Time
	}{{nil, queueTestNow()}, {t.Context(), time.Time{}}, {t.Context(), time.Date(10000, 1, 1, 0, 0, 0, 0, time.UTC)}} {
		if _, err := q.RunDue(input.ctx, input.now); !errors.Is(err, ErrQueueConfiguration) {
			t.Fatalf("invalid run input: %v", err)
		}
	}
	if calls != 0 || queueTestEntry(t, q).Attempts != 0 {
		t.Fatal("invalid inputs consumed attempt")
	}
}

func TestDeliveryQueueUnauthorizedAndForbiddenAreConfigurationNotRetry(t *testing.T) {
	for _, code := range []int{401, 403} {
		t.Run(fmt.Sprint(code), func(t *testing.T) {
			q := queueTestOpen(t, queueTestPrivateDir(t))
			var calls int
			queueTestActivate(t, q, queueTestSender(func(context.Context, PreparedDelivery) (TelegramReceipt, error) {
				calls++
				return TelegramReceipt{}, &TelegramError{Kind: "rejected", StatusCode: code, Retryable: true}
			}))
			queueTestEnqueue(t, q, queueFixture())
			queueTestRun(t, q, queueTestNow())
			e := queueTestEntry(t, q)
			if e.Status != QueueFailed || e.Exhausted || e.Outcome != "configuration" {
				t.Fatalf("auth failure classification: %+v", e)
			}
			queueTestRun(t, q, queueTestNow().Add(time.Hour))
			if calls != 1 {
				t.Fatal("unauthorized sender retried")
			}
		})
	}
}
