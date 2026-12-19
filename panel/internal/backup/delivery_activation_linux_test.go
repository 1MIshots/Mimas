//go:build linux

package backup

import (
	"context"
	"testing"
	"time"
)

func TestDeliveryActivationGateDoesNotReviveRestoredQueue(t *testing.T) {
	directory := queueTestPrivateDir(t)
	prior := queueTestOpen(t, directory)
	var deliveries int
	sender := queueTestSender(func(ctx context.Context, p PreparedDelivery) (TelegramReceipt, error) {
		deliveries++
		return queueTestOK(ctx, p)
	})
	queueTestActivate(t, prior, sender)
	p := telegramFixture()
	queueTestEnqueue(t, prior, p)
	if err := prior.Close(); err != nil {
		t.Fatal(err)
	}
	restored := queueTestOpen(t, directory)
	pair := activationTestVersion(31)
	gate := activationTestNew(t, activationTestAllow, activationTestEcho)
	activationTestConfigure(t, gate, pair)
	if err := gate.Enable(t.Context(), pair); err != nil {
		t.Fatal(err)
	}
	activationTestEnabled(t, gate, pair, true)
	// A successful probe and separately reopening the worker gate still cannot
	// reactivate restored entries: each snapshot needs fresh authorization.
	queueTestActivate(t, restored, sender)
	queueTestRun(t, restored, queueTestNow().Add(time.Hour))
	if e := queueTestEntry(t, restored); deliveries != 0 || e.Status != QueueSuspended || e.Attempts != 0 {
		t.Fatalf("restored row revived: %+v, deliveries %d", e, deliveries)
	}
}
