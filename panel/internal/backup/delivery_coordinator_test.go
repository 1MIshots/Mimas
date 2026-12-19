//go:build linux

package backup

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"net/url"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/alerts"
)

// Everything passed through the coordinator is synthetic. The queue uses a
// temporary local directory; neither fake opens a network or database session.
const coordinatorPrivateMarker = "123456:synthetic_coordinator_secret"

var coordinatorNow = time.Date(2026, 12, 19, 15, 30, 0, 0, time.UTC)

type coordinatorSenderFunc func(context.Context, PreparedDelivery) (TelegramReceipt, error)

func (f coordinatorSenderFunc) Deliver(ctx context.Context, p PreparedDelivery) (TelegramReceipt, error) {
	return f(ctx, p)
}

type coordinatorAlertCall struct {
	digest string
	reason alerts.BackupDeliveryReason
}

type coordinatorSink struct {
	calls   []coordinatorAlertCall
	records map[coordinatorAlertCall]bool
	fail    error
}

func (s *coordinatorSink) put(_ context.Context, digest string, reason alerts.BackupDeliveryReason) error {
	call := coordinatorAlertCall{digest, reason}
	s.calls = append(s.calls, call)
	if s.fail != nil {
		return s.fail
	}
	// Like RaiseBackupDelivery, a successful identical observation is a no-op.
	if s.records == nil {
		s.records = make(map[coordinatorAlertCall]bool)
	}
	s.records[call] = true
	return nil
}

func coordinatorDirectory(t *testing.T) string {
	t.Helper()
	return filepath.Join(t.TempDir(), "queue")
}

func coordinatorQueue(t *testing.T, directory string, attempts int) *DeliveryQueue {
	t.Helper()
	q, err := OpenDeliveryQueue(directory, QueuePolicy{MaxAttempts: attempts, BaseDelay: time.Minute, MaxDelay: 10 * time.Minute})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = q.Close() })
	return q
}

func coordinatorOpen(t *testing.T, directory string, attempts int, sink *coordinatorSink) *DeliveryCoordinator {
	t.Helper()
	c, err := OpenDeliveryCoordinator(directory, QueuePolicy{MaxAttempts: attempts, BaseDelay: time.Minute, MaxDelay: 10 * time.Minute}, sink.put)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = c.Close() })
	return c
}

func coordinatorActivate(t *testing.T, c *DeliveryCoordinator, s coordinatorSenderFunc) {
	t.Helper()
	if err := c.Activate(s); err != nil {
		t.Fatal(err)
	}
}

func coordinatorEnqueue(t *testing.T, c *DeliveryCoordinator, r Result) QueueEntry {
	t.Helper()
	e, err := c.Enqueue(t.Context(), r)
	if err != nil {
		t.Fatal(err)
	}
	return e
}

func coordinatorTick(t *testing.T, c *DeliveryCoordinator, now time.Time) []QueueEntry {
	t.Helper()
	e, err := c.Tick(t.Context(), now)
	if err != nil {
		t.Fatal(err)
	}
	return e
}

func coordinatorOnly(t *testing.T, entries []QueueEntry, status QueueStatus) QueueEntry {
	t.Helper()
	if len(entries) != 1 || entries[0].Status != status {
		t.Fatalf("got entries %+v, want one %s", entries, status)
	}
	return entries[0]
}

func coordinatorOnlyAlert(t *testing.T, sink *coordinatorSink, digest string, reason alerts.BackupDeliveryReason) {
	t.Helper()
	want := coordinatorAlertCall{digest, reason}
	if !reflect.DeepEqual(sink.records, map[coordinatorAlertCall]bool{want: true}) {
		t.Fatalf("idempotent alert records = %+v, want exactly (%s, %s)", sink.records, digest, reason)
	}
	for _, got := range sink.calls {
		if got != want {
			t.Fatalf("sink call = %+v, want %+v", got, want)
		}
	}
}

func coordinatorSyntheticFailure() error {
	return &url.Error{Op: "Post", URL: "https://api.telegram.org/bot" + coordinatorPrivateMarker + "/sendDocument", Err: errors.New("/srv/private/copy.age")}
}

func coordinatorCheckSafeError(t *testing.T, err error) {
	t.Helper()
	if err == nil {
		t.Fatal("expected a sanitized error")
	}
	for _, form := range []string{err.Error(), fmt.Sprintf("%v", err), fmt.Sprintf("%+v", err), fmt.Sprintf("%#v", err)} {
		for _, forbidden := range []string{coordinatorPrivateMarker, "api.telegram.org/bot", "/srv/private/", privateBackupMarker} {
			if strings.Contains(form, forbidden) {
				t.Fatalf("error disclosed private data: %q", form)
			}
		}
	}
	if errors.Unwrap(err) != nil {
		t.Fatal("coordinator exposed error cause")
	}
}

func TestDeliveryCoordinatorConstructorRequiresDisabledOwnedQueue(t *testing.T) {
	sink := &coordinatorSink{}
	q := coordinatorQueue(t, coordinatorDirectory(t), 2)
	if _, err := newDeliveryCoordinator(nil, sink.put); err == nil {
		t.Fatal("nil queue accepted")
	}
	if _, err := newDeliveryCoordinator(q, nil); err == nil {
		t.Fatal("nil sink accepted")
	}
	calls := 0
	if err := q.Activate(coordinatorSenderFunc(func(context.Context, PreparedDelivery) (TelegramReceipt, error) {
		calls++
		return TelegramReceipt{}, coordinatorSyntheticFailure()
	})); err != nil {
		t.Fatal(err)
	}
	if _, err := newDeliveryCoordinator(q, sink.put); err == nil {
		t.Fatal("running queue bypassed constructor gate")
	}
	if err := q.Close(); err != nil {
		t.Fatal(err)
	}
	if _, err := newDeliveryCoordinator(q, sink.put); err == nil {
		t.Fatal("closed queue accepted")
	}
	if calls != 0 || len(sink.calls) != 0 {
		t.Fatal("coordinator construction had outbound side effects")
	}
}

func TestDeliveryCoordinatorDisabledGatePrecedesSourceRead(t *testing.T) {
	sink := &coordinatorSink{}
	c := coordinatorOpen(t, coordinatorDirectory(t), 2, sink)
	r := testDeliveryBytes(t, []byte("synthetic ciphertext that won't be sent"))
	if err := os.Remove(r.Path); err != nil {
		t.Fatal(err)
	}
	if _, err := c.Enqueue(t.Context(), r); !errors.Is(err, ErrQueueDisabled) {
		t.Fatalf("disabled enqueue tried to prepare source: %v", err)
	}
	if entries, err := c.Tick(t.Context(), coordinatorNow); !errors.Is(err, ErrQueueDisabled) || len(entries) != 0 {
		t.Fatalf("disabled tick did work: %v %v", entries, err)
	}
	if err := c.ReconcileAlerts(t.Context()); !errors.Is(err, ErrQueueDisabled) {
		t.Fatalf("disabled reconcile: %v", err)
	}
	if len(sink.calls) != 0 {
		t.Fatal("disabled coordinator called alert sink")
	}
}

func TestDeliveryCoordinatorAcceptsVerifiedPublicationOnly(t *testing.T) {
	sink := &coordinatorSink{}
	c := coordinatorOpen(t, coordinatorDirectory(t), 2, sink)
	payload := []byte("coordinator synthetic ciphertext")
	r := testDeliveryBytes(t, payload)
	calls := 0
	coordinatorActivate(t, c, func(_ context.Context, p PreparedDelivery) (TelegramReceipt, error) {
		calls++
		m := p.Metadata()
		h := sha256.Sum256(payload)
		if m.SHA256 != hex.EncodeToString(h[:]) || m.Size != int64(len(payload)) || m.Mode != DeliveryArchive || !generationPattern.MatchString(m.Name) {
			t.Fatalf("unexpected output metadata: %+v", m)
		}
		reader, ok := p.Archive()
		if !ok {
			t.Fatal("prepared file was missing")
		}
		got, err := io.ReadAll(reader)
		if err != nil || !bytes.Equal(got, payload) {
			t.Fatalf("wrong snapshot bytes or error: %v", err)
		}
		return TelegramReceipt{MessageID: 21, Mode: m.Mode}, nil
	})
	for _, fake := range []Result{{}, {Path: r.Path, SHA256: r.SHA256, Manifest: r.Manifest}} {
		_, err := c.Enqueue(t.Context(), fake)
		coordinatorCheckSafeError(t, err)
	}
	bad := testDeliveryBytes(t, []byte("bad data"))
	if err := os.WriteFile(bad.Path, []byte("tampered"), 0600); err != nil {
		t.Fatal(err)
	}
	_, err := c.Enqueue(t.Context(), bad)
	coordinatorCheckSafeError(t, err)
	if len(coordinatorTick(t, c, coordinatorNow)) != 0 || calls != 0 || len(sink.calls) != 0 {
		t.Fatal("unverified result enqueued, sent, or raised an alert")
	}
	path, digest := r.Path, r.SHA256
	r.Path, r.SHA256 = "/srv/private/forged.age", strings.Repeat("f", 64)
	queued := coordinatorEnqueue(t, c, r)
	if queued.Metadata.SHA256 != digest || queued.Status != QueuePending || calls != 0 {
		t.Fatalf("enqueue used untrusted fields or sent before tick: %+v", queued)
	}
	if err := os.Remove(path); err != nil {
		t.Fatal(err)
	}
	sent := coordinatorOnly(t, coordinatorTick(t, c, coordinatorNow), QueueDelivered)
	if sent.Metadata.SHA256 != digest || sent.MessageID != 21 || calls != 1 || len(sink.calls) != 0 {
		t.Fatalf("normal delivery raised alert or didn't use verified snapshot: %+v", sent)
	}
}

func TestDeliveryCoordinatorMetadataOnlyEmitsOneStableAlert(t *testing.T) {
	sink := &coordinatorSink{}
	c := coordinatorOpen(t, coordinatorDirectory(t), 2, sink)
	r := testDeliveryPublication(t, func(w io.Writer) error {
		_, err := io.CopyN(w, deliveryZeros{}, 50_000_001)
		return err
	})
	calls := 0
	coordinatorActivate(t, c, func(_ context.Context, p PreparedDelivery) (TelegramReceipt, error) {
		calls++
		if body, ok := p.Archive(); ok || body != nil || p.Metadata().Mode != DeliveryMetadataOnly || p.Metadata().SHA256 != r.SHA256 {
			t.Fatalf("oversized PreparedDelivery is not neutral metadata: %+v", p.Metadata())
		}
		return TelegramReceipt{MessageID: 22, Mode: p.Metadata().Mode}, nil
	})
	coordinatorEnqueue(t, c, r)
	if len(sink.calls) != 0 {
		t.Fatal("enqueue raised an alert without a receipt")
	}
	coordinatorOnly(t, coordinatorTick(t, c, coordinatorNow), QueueMetadataOnly)
	coordinatorOnlyAlert(t, sink, r.SHA256, alerts.BackupDeliveryMetadataOnly)
	coordinatorOnly(t, []QueueEntry{coordinatorEnqueue(t, c, r)}, QueueMetadataOnly)
	if len(coordinatorTick(t, c, coordinatorNow.Add(time.Hour))) != 0 {
		t.Fatal("terminal metadata-only result was sent again")
	}
	if err := c.ReconcileAlerts(t.Context()); err != nil {
		t.Fatal(err)
	}
	coordinatorOnlyAlert(t, sink, r.SHA256, alerts.BackupDeliveryMetadataOnly)
	if calls != 1 {
		t.Fatalf("sent %d times", calls)
	}
	if info, err := os.Stat(r.Path); err != nil || info.Size() != 50_000_001 {
		t.Fatal("delivery changed the local copy")
	}
}

func TestDeliveryCoordinatorConfigurationOutcomesAlertWithoutRetry(t *testing.T) {
	for _, kind := range []string{"configuration", "chat", "migration", "redirect"} {
		t.Run(kind, func(t *testing.T) {
			sink := &coordinatorSink{}
			c := coordinatorOpen(t, coordinatorDirectory(t), 3, sink)
			r := testDeliveryBytes(t, []byte("synthetic config condition"))
			calls := 0
			coordinatorActivate(t, c, func(context.Context, PreparedDelivery) (TelegramReceipt, error) {
				calls++
				return TelegramReceipt{}, &TelegramError{Kind: kind, Retryable: true}
			})
			coordinatorEnqueue(t, c, r)
			result := coordinatorOnly(t, coordinatorTick(t, c, coordinatorNow), QueueFailed)
			if result.Exhausted || result.Attempts != 1 {
				t.Fatalf("configuration failure incorrectly exhausted retry policy: %+v", result)
			}
			coordinatorOnlyAlert(t, sink, r.SHA256, alerts.BackupDeliveryConfiguration)
			if len(coordinatorTick(t, c, coordinatorNow.Add(time.Hour))) != 0 || calls != 1 {
				t.Fatal("retried failing configuration")
			}
		})
	}
}

func TestDeliveryCoordinatorWaitsForRetryExhaustionBeforeAlert(t *testing.T) {
	sink := &coordinatorSink{}
	c := coordinatorOpen(t, coordinatorDirectory(t), 2, sink)
	r := testDeliveryBytes(t, []byte("synthetic temporarily unavailable"))
	calls := 0
	coordinatorActivate(t, c, func(context.Context, PreparedDelivery) (TelegramReceipt, error) {
		calls++
		return TelegramReceipt{}, &TelegramError{Kind: "timeout", Retryable: true, RetryAfter: 2 * time.Minute}
	})
	coordinatorEnqueue(t, c, r)
	pending := coordinatorOnly(t, coordinatorTick(t, c, coordinatorNow), QueuePending)
	if pending.NextAttemptAt.Before(coordinatorNow.Add(2*time.Minute)) || len(sink.calls) != 0 {
		t.Fatalf("didn't respect retry delay or alerted prematurely: %+v", pending)
	}
	if len(coordinatorTick(t, c, pending.NextAttemptAt.Add(-time.Nanosecond))) != 0 || calls != 1 || len(sink.calls) != 0 {
		t.Fatal("retried one nanosecond too early or sent attention while pending")
	}
	exhausted := coordinatorOnly(t, coordinatorTick(t, c, pending.NextAttemptAt), QueueFailed)
	if !exhausted.Exhausted || exhausted.Attempts != 2 || calls != 2 {
		t.Fatalf("expected exhausted policy: %+v, calls %d", exhausted, calls)
	}
	coordinatorOnlyAlert(t, sink, r.SHA256, alerts.BackupDeliveryRetryExhausted)
}

func TestDeliveryCoordinatorNonAttentionFailuresAreNotMapped(t *testing.T) {
	for name, failure := range map[string]error{
		"source":         &TelegramError{Kind: "source"},
		"cancelled":      &TelegramError{Kind: "cancelled"},
		"other-rejected": &TelegramError{Kind: "rejected", StatusCode: 413},
		"unsafe-other":   coordinatorSyntheticFailure(),
	} {
		t.Run(name, func(t *testing.T) {
			sink := &coordinatorSink{}
			c := coordinatorOpen(t, coordinatorDirectory(t), 2, sink)
			r := testDeliveryBytes(t, []byte("synthetic unexpected failure"))
			coordinatorActivate(t, c, func(context.Context, PreparedDelivery) (TelegramReceipt, error) {
				return TelegramReceipt{}, failure
			})
			coordinatorEnqueue(t, c, r)
			e := coordinatorOnly(t, coordinatorTick(t, c, coordinatorNow), QueueFailed)
			if len(sink.calls) != 0 || e.Exhausted {
				t.Fatalf("unexpected failure misclassified as attention: %+v", e)
			}
			if strings.Contains(fmt.Sprintf("%+v %#v", e, e), coordinatorPrivateMarker) {
				t.Fatal("unsafe sender failure reflected in queue entry")
			}
		})
	}
}

func TestDeliveryCoordinatorRetriesFailedAlertWithoutSendingAgain(t *testing.T) {
	underlying := coordinatorSyntheticFailure()
	sink := &coordinatorSink{fail: underlying}
	c := coordinatorOpen(t, coordinatorDirectory(t), 2, sink)
	r := testDeliveryBytes(t, []byte("synthetic config result for fail/reconcile"))
	calls := 0
	coordinatorActivate(t, c, func(context.Context, PreparedDelivery) (TelegramReceipt, error) {
		calls++
		return TelegramReceipt{}, &TelegramError{Kind: "chat"}
	})
	coordinatorEnqueue(t, c, r)
	entries, err := c.Tick(t.Context(), coordinatorNow)
	coordinatorOnly(t, entries, QueueFailed)
	coordinatorCheckSafeError(t, err)
	if !errors.Is(err, ErrDeliveryCoordinatorAlert) || errors.Is(err, underlying) {
		t.Fatalf("did not replace arbitrary sink error: %v", err)
	}
	if !reflect.DeepEqual(sink.calls, []coordinatorAlertCall{{r.SHA256, alerts.BackupDeliveryConfiguration}}) || len(sink.records) != 0 {
		t.Fatal("failed sink attempt did not use only the expected attention key")
	}
	if err := c.ReconcileAlerts(t.Context()); !errors.Is(err, ErrDeliveryCoordinatorAlert) || calls != 1 {
		t.Fatalf("failed alert retried transfer or lost error: %v, calls %d", err, calls)
	}
	sink.fail = nil
	if err := c.ReconcileAlerts(t.Context()); err != nil {
		t.Fatal(err)
	}
	if entries := coordinatorTick(t, c, coordinatorNow.Add(time.Hour)); len(entries) != 0 || calls != 1 || len(sink.calls) != 4 {
		t.Fatalf("alert recovery changed sender count, or re-raised a delivered alert: %v, %d sends, %d alerts", entries, calls, len(sink.calls))
	}
	coordinatorOnlyAlert(t, sink, r.SHA256, alerts.BackupDeliveryConfiguration)
}

func TestDeliveryCoordinatorReopenDoesNotReplayWithoutVerifiedEnqueue(t *testing.T) {
	dir := coordinatorDirectory(t)
	firstSink := &coordinatorSink{}
	first := coordinatorOpen(t, dir, 3, firstSink)
	r := testDeliveryBytes(t, []byte("old synthetic pending file"))
	oldCalls, newCalls := 0, 0
	coordinatorActivate(t, first, func(context.Context, PreparedDelivery) (TelegramReceipt, error) {
		oldCalls++
		return TelegramReceipt{}, &TelegramError{Kind: "timeout", Retryable: true}
	})
	coordinatorEnqueue(t, first, r)
	pending := coordinatorOnly(t, coordinatorTick(t, first, coordinatorNow), QueuePending)
	if err := first.Close(); err != nil {
		t.Fatal(err)
	}
	newSink := &coordinatorSink{}
	second := coordinatorOpen(t, dir, 3, newSink)
	later := pending.NextAttemptAt.Add(time.Hour)
	if _, err := second.Tick(t.Context(), later); !errors.Is(err, ErrQueueDisabled) {
		t.Fatalf("reopened coordinator activated automatically: %v", err)
	}
	coordinatorActivate(t, second, func(_ context.Context, p PreparedDelivery) (TelegramReceipt, error) {
		newCalls++
		return TelegramReceipt{MessageID: 31, Mode: p.Metadata().Mode}, nil
	})
	if len(coordinatorTick(t, second, later)) != 0 || newCalls != 0 || oldCalls != 1 || len(newSink.calls)+len(firstSink.calls) != 0 {
		t.Fatal("fresh activation revived old pending transfer or alert")
	}
	fake := Result{Path: r.Path, SHA256: r.SHA256, Manifest: r.Manifest}
	if _, err := second.Enqueue(t.Context(), fake); err == nil {
		t.Fatal("copied fields reauthorized old transfer")
	}
	if e := coordinatorEnqueue(t, second, r); e.Attempts != 1 || !e.NextAttemptAt.Equal(pending.NextAttemptAt) {
		t.Fatalf("explicit verified reauthorization reset old budget or delay: %+v", e)
	}
	if e := coordinatorOnly(t, coordinatorTick(t, second, later), QueueDelivered); e.Attempts != 2 || oldCalls != 1 || newCalls != 1 || len(newSink.calls) != 0 {
		t.Fatalf("explicit reauthorization didn't transfer exactly once to current sender: %+v", e)
	}
}

func TestDeliveryCoordinatorReconcilesDurableAlertAfterReopenWithoutTransfer(t *testing.T) {
	dir := coordinatorDirectory(t)
	firstSink := &coordinatorSink{fail: coordinatorSyntheticFailure()}
	first := coordinatorOpen(t, dir, 2, firstSink)
	r := testDeliveryBytes(t, []byte("durable synthetic terminal alert"))
	coordinatorActivate(t, first, func(context.Context, PreparedDelivery) (TelegramReceipt, error) {
		return TelegramReceipt{}, &TelegramError{Kind: "configuration"}
	})
	coordinatorEnqueue(t, first, r)
	if e, err := first.Tick(t.Context(), coordinatorNow); !errors.Is(err, ErrDeliveryCoordinatorAlert) || len(e) != 1 || e[0].Status != QueueFailed {
		t.Fatalf("terminal result not retained on sink error: %v %v", e, err)
	}
	if err := first.Close(); err != nil {
		t.Fatal(err)
	}
	newSink := &coordinatorSink{}
	second := coordinatorOpen(t, dir, 2, newSink)
	if err := second.ReconcileAlerts(t.Context()); !errors.Is(err, ErrQueueDisabled) || len(newSink.calls) != 0 {
		t.Fatalf("reopen emitted alert while disabled: %v", err)
	}
	newCalls := 0
	coordinatorActivate(t, second, func(_ context.Context, p PreparedDelivery) (TelegramReceipt, error) {
		newCalls++
		return TelegramReceipt{MessageID: 32, Mode: p.Metadata().Mode}, nil
	})
	if err := second.ReconcileAlerts(t.Context()); err != nil {
		t.Fatal(err)
	}
	coordinatorOnlyAlert(t, newSink, r.SHA256, alerts.BackupDeliveryConfiguration)
	if len(coordinatorTick(t, second, coordinatorNow.Add(time.Hour))) != 0 || newCalls != 0 || len(newSink.calls) != 2 {
		t.Fatal("restart retried terminal delivery or failed expected idempotent alert reconciliation")
	}
	coordinatorOnlyAlert(t, newSink, r.SHA256, alerts.BackupDeliveryConfiguration)
}

func TestDeliveryCoordinatorDisableSuspendsAndCancelsSideEffects(t *testing.T) {
	sink := &coordinatorSink{}
	c := coordinatorOpen(t, coordinatorDirectory(t), 2, sink)
	r := testDeliveryBytes(t, []byte("synthetic suspended publication"))
	calls := 0
	sender := coordinatorSenderFunc(func(_ context.Context, p PreparedDelivery) (TelegramReceipt, error) {
		calls++
		return TelegramReceipt{MessageID: 41, Mode: p.Metadata().Mode}, nil
	})
	coordinatorActivate(t, c, sender)
	coordinatorEnqueue(t, c, r)
	ctx, cancel := context.WithCancelCause(t.Context())
	cancel(errors.New(coordinatorPrivateMarker))
	if _, err := c.Tick(ctx, coordinatorNow); !errors.Is(err, ErrQueueCanceled) {
		t.Fatalf("cancelled tick: %v", err)
	} else {
		coordinatorCheckSafeError(t, err)
	}
	if err := c.ReconcileAlerts(ctx); !errors.Is(err, ErrQueueCanceled) {
		t.Fatalf("cancelled reconcile: %v", err)
	}
	if err := c.Disable(); err != nil {
		t.Fatal(err)
	}
	if _, err := c.Tick(t.Context(), coordinatorNow); !errors.Is(err, ErrQueueDisabled) {
		t.Fatalf("disabled tick: %v", err)
	}
	coordinatorActivate(t, c, sender)
	if got := coordinatorTick(t, c, coordinatorNow); len(got) != 0 || calls != 0 || len(sink.calls) != 0 {
		t.Fatal("disable/cancel/reactivate touched archive delivery")
	}
	coordinatorEnqueue(t, c, r)
	coordinatorOnly(t, coordinatorTick(t, c, coordinatorNow), QueueDelivered)
	if calls != 1 || len(sink.calls) != 0 {
		t.Fatal("explicit reauthorization did not work")
	}
}

func TestDeliveryCoordinatorPublicOpenOwnsQueueLock(t *testing.T) {
	dir := coordinatorDirectory(t)
	sink := &coordinatorSink{}
	policy := QueuePolicy{MaxAttempts: 2, BaseDelay: time.Minute, MaxDelay: time.Minute}
	if _, err := OpenDeliveryCoordinator(dir, policy, nil); !errors.Is(err, ErrQueueConfiguration) {
		t.Fatalf("nil sink open: %v", err)
	}
	if _, err := os.Stat(dir); !os.IsNotExist(err) {
		t.Fatalf("invalid open touched the queue directory: %v", err)
	}
	first := coordinatorOpen(t, dir, 2, sink)
	if _, err := OpenDeliveryCoordinator(dir, policy, sink.put); !errors.Is(err, ErrQueueBusy) {
		t.Fatalf("second coordinator acquired owned queue: %v", err)
	}
	if err := first.Close(); err != nil {
		t.Fatal(err)
	}
	second := coordinatorOpen(t, dir, 2, sink)
	if err := second.ReconcileAlerts(t.Context()); !errors.Is(err, ErrQueueDisabled) || len(sink.calls) != 0 {
		t.Fatalf("reopen after lock release crossed activation barrier: %v", err)
	}
}

func TestDeliveryCoordinatorDoesNotAlertOrSendOnBrokenQueue(t *testing.T) {
	dir := coordinatorDirectory(t)
	sink := &coordinatorSink{}
	c := coordinatorOpen(t, dir, 2, sink)
	r := testDeliveryBytes(t, []byte("synthetic publication for failed queue claim"))
	calls := 0
	coordinatorActivate(t, c, func(context.Context, PreparedDelivery) (TelegramReceipt, error) {
		calls++
		return TelegramReceipt{}, &TelegramError{Kind: "configuration"}
	})
	coordinatorEnqueue(t, c, r)
	if err := os.Rename(dir, dir+"-moved"); err != nil {
		t.Fatal(err)
	}
	if got, err := c.Tick(t.Context(), coordinatorNow); !errors.Is(err, ErrQueueStore) || len(got) != 0 {
		t.Fatalf("broken claim: %v %v", got, err)
	}
	if err := c.ReconcileAlerts(t.Context()); !errors.Is(err, ErrQueueDisabled) {
		t.Fatalf("broken queue must close the coordinator gate: %v", err)
	}
	if calls != 0 || len(sink.calls) != 0 {
		t.Fatal("broken queue attempted send or alert")
	}
	if _, err := os.Stat(r.Path); err != nil {
		t.Fatalf("queue error changed local publication: %v", err)
	}
}
