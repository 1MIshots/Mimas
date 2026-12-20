//go:build linux

package backup

import (
	"context"
	"errors"
	"path/filepath"
	"sync/atomic"
	"testing"
	"time"
)

// This is an isolated composition check, not application wiring: the queue
// and settings are explicitly controlled here. A successful settings probe
// must never be interpreted as reauthorization of restored archive records.
func TestDeliverySettingsScenarioFreshActivationCannotReplayRestoredQueue(t *testing.T) {
	directory := filepath.Join(t.TempDir(), "queue")
	policy := QueuePolicy{MaxAttempts: 3, BaseDelay: time.Minute, MaxDelay: time.Hour}
	q, err := OpenDeliveryQueue(directory, policy)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = q.Close() }()
	var sends atomic.Int64
	sender := queueTestSender(func(context.Context, PreparedDelivery) (TelegramReceipt, error) {
		sends.Add(1)
		return TelegramReceipt{MessageID: 1, Mode: DeliveryArchive}, nil
	})
	if err := q.Activate(sender); err != nil {
		t.Fatal(err)
	}
	fixture := queueFixture()
	if _, err := q.Enqueue(t.Context(), fixture); err != nil {
		t.Fatal(err)
	}
	if err := q.Close(); err != nil {
		t.Fatal(err)
	}
	q, err = OpenDeliveryQueue(directory, policy)
	if err != nil {
		t.Fatal(err)
	}
	entries := q.Entries()
	if len(entries) != 1 || entries[0].Status != QueueSuspended {
		t.Fatal("reopened record is not suspended")
	}
	s := settingsScenarioNew(t, settingsScenarioAllow, func(context.Context, DeliverySettingsPair) error { return nil })
	v := settingsScenarioConfigure(t, s, 7002, settingsScenarioRef(2))
	if err := s.Enable(t.Context(), v); err != nil {
		t.Fatal(err)
	}
	if _, err := q.RunDue(t.Context(), time.Now().Add(24*time.Hour)); !errors.Is(err, ErrQueueDisabled) {
		t.Fatalf("settings affected disabled queue: %v", err)
	}
	if err := q.Activate(sender); err != nil {
		t.Fatal(err)
	}
	if _, err := q.RunDue(t.Context(), time.Now().Add(24*time.Hour)); err != nil {
		t.Fatal(err)
	}
	if sends.Load() != 0 {
		t.Fatal("activation revived restored record without explicit enqueue")
	}
	entries = q.Entries()
	if len(entries) != 1 || entries[0].Status != QueueSuspended || entries[0].Attempts != 0 {
		t.Fatal("activation mutated restored retry state")
	}
}
