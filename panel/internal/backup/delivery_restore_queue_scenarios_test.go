//go:build linux

package backup

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"sync/atomic"
	"testing"
	"time"
)

func TestDeliveryRestoreScenarioRealQueueRequiresFreshSnapshotAfterLoad(t *testing.T) {
	directory := filepath.Join(t.TempDir(), "queue")
	q := queueTestOpen(t, directory)
	var calls atomic.Int64
	sender := queueTestSender(func(ctx context.Context, p PreparedDelivery) (TelegramReceipt, error) {
		calls.Add(1)
		return queueTestOK(ctx, p)
	})
	queueTestActivate(t, q, sender)
	queueTestEnqueue(t, q, queueFixture())
	r := restoreScenarioNew(t, q, func(context.Context, DeliverySettingsPair) error { return nil })
	if entry := queueTestEntry(t, q); entry.Status != QueueSuspended || entry.Attempts != 0 {
		t.Fatal("constructor did not suspend pending snapshot")
	}
	v := restoreScenarioLoad(t, r, restoreScenarioMetadata(1))
	if err := r.Enable(t.Context(), v); err != nil {
		t.Fatal(err)
	}
	if _, err := q.RunDue(t.Context(), queueTestNow()); !errors.Is(err, ErrQueueDisabled) {
		t.Fatal("load or settings enable activated queue")
	}
	// Deliberately model a future authorized queue activation. Even that
	// separate action cannot recreate a verified in-memory snapshot.
	queueTestActivate(t, q, sender)
	queueTestRun(t, q, queueTestNow().Add(24*time.Hour))
	if calls.Load() != 0 || queueTestEntry(t, q).Status != QueueSuspended {
		t.Fatal("old snapshot revived without explicit enqueue")
	}
	if err := r.Reset(); err != nil {
		t.Fatal(err)
	}
	if err := q.Close(); err != nil {
		t.Fatal(err)
	}
	reopened, err := OpenDeliveryQueue(directory, queueTestPolicy())
	if err != nil {
		t.Fatal(err)
	}
	defer reopened.Close()
	next := restoreScenarioNew(t, reopened, func(context.Context, DeliverySettingsPair) error { return nil })
	restored := restoreScenarioLoad(t, next, restoreScenarioMetadata(1))
	if restored == v || next.EnabledFor(v) || next.EnabledFor(restored) {
		t.Fatal("restored metadata inherited approval")
	}
	queueTestActivate(t, reopened, sender)
	queueTestRun(t, reopened, queueTestNow().Add(48*time.Hour))
	if calls.Load() != 0 {
		t.Fatal("reopened queue replayed stale snapshot")
	}
	e := queueTestEntry(t, reopened)
	if e.Status != QueueSuspended || e.Attempts != 0 {
		t.Fatal("restore lost suspended state/budget")
	}
}

func TestDeliveryRestoreScenarioResetDrainsCurrentQueueOperationBeforeReturn(t *testing.T) {
	q := queueTestOpen(t, filepath.Join(t.TempDir(), "queue"))
	r := restoreScenarioNew(t, q, func(context.Context, DeliverySettingsPair) error { return nil })
	old := restoreScenarioActive(t, r)
	entered, release := make(chan struct{}), make(chan struct{})
	queueTestActivate(t, q, queueTestSender(func(context.Context, PreparedDelivery) (TelegramReceipt, error) {
		close(entered)
		<-release
		return TelegramReceipt{}, &TelegramError{Kind: "transport", Retryable: true}
	}))
	queueTestEnqueue(t, q, queueFixture())
	runDone := make(chan error, 1)
	go func() { _, err := q.RunDue(t.Context(), queueTestNow()); runDone <- err }()
	settingsScenarioWait(t, entered)
	resetDone := make(chan error, 1)
	go func() { resetDone <- r.Reset() }()
	// Observe the immediate metadata revocation without depending on sleeps.
	// An already-started queue operation may still finish its batch; the
	// boundary claims only successful suspension after Reset returns.
	deadline := time.After(5 * time.Second)
	for r.EnabledFor(old) {
		runtime.Gosched()
		select {
		case <-deadline:
			t.Fatal("settings were not revoked before queue drained")
		default:
		}
	}
	select {
	case err := <-resetDone:
		t.Fatalf("reset did not wait for queue operation: %v", err)
	default:
	}
	close(release)
	if err := settingsScenarioWait(t, runDone); err != nil {
		t.Fatal(err)
	}
	if err := settingsScenarioWait(t, resetDone); err != nil {
		t.Fatal(err)
	}
	e := queueTestEntry(t, q)
	if e.Status != QueueSuspended || e.Attempts != 1 {
		t.Fatal("drained retry not suspended with preserved attempt")
	}
	if _, err := q.RunDue(t.Context(), queueTestNow().Add(24*time.Hour)); !errors.Is(err, ErrQueueDisabled) {
		t.Fatal("queue not disabled after reset returned")
	}
	restoreScenarioNoOldPair(t, r, old)
}

func TestDeliveryRestoreScenarioClosedQueueDoesNotPermitMetadataLoad(t *testing.T) {
	q := queueTestOpen(t, filepath.Join(t.TempDir(), "queue"))
	r := restoreScenarioNew(t, q, func(context.Context, DeliverySettingsPair) error { return nil })
	old := restoreScenarioActive(t, r)
	if err := q.Close(); err != nil {
		t.Fatal(err)
	}
	called := false
	v, err := r.Load(t.Context(), func(context.Context) (DeliveryRestoreMetadata, error) {
		called = true
		return restoreScenarioMetadata(2), nil
	})
	if !errors.Is(err, ErrDeliveryRestoreSuspend) || called || v != (DeliveryPairVersion{}) {
		t.Fatal("closed queue allowed successful load")
	}
	restoreScenarioNoOldPair(t, r, old)
}

func TestDeliveryRestoreScenarioQueueStoreFailureDoesNotCertifySuspension(t *testing.T) {
	directory := filepath.Join(t.TempDir(), "queue")
	q := queueTestOpen(t, directory)
	r := restoreScenarioNew(t, q, func(context.Context, DeliverySettingsPair) error { return nil })
	old := restoreScenarioActive(t, r)
	queueTestActivate(t, q, queueTestSender(queueTestOK))
	queueTestEnqueue(t, q, queueFixture())
	// This corrupts only synthetic temporary queue permissions, requiring the
	// real store to refuse persistence rather than claim successful suspension.
	if err := os.Chmod(directory, 0755); err != nil {
		t.Fatal(err)
	}
	called := false
	v, err := r.Load(t.Context(), func(context.Context) (DeliveryRestoreMetadata, error) {
		called = true
		return restoreScenarioMetadata(2), nil
	})
	if !errors.Is(err, ErrDeliveryRestoreSuspend) || called || v != (DeliveryPairVersion{}) {
		t.Fatal("uncommitted suspension allowed metadata publication")
	}
	if r.EnabledFor(old) {
		t.Fatal("store failure retained settings approval")
	}
	if _, err := q.RunDue(t.Context(), queueTestNow()); !errors.Is(err, ErrQueueStore) {
		t.Fatal("damaged queue remained dispatchable")
	}
}
