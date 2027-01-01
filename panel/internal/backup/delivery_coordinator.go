package backup

import (
	"context"
	"errors"
	"fmt"
	"io"
	"sync"
	"time"

	"github.com/1mishots/mimas/panel/internal/alerts"
)

// DeliveryAlertSink records one typed, safe condition for a ciphertext
// digest. It must be idempotent by digest and reason, e.g. a transaction that
// calls alerts.RaiseBackupDelivery and commits before reporting success. It
// must honor context cancellation and must not call back into this coordinator
// or the underlying queue. Raw transport errors and secrets never enter it.
type DeliveryAlertSink func(context.Context, string, alerts.BackupDeliveryReason) error

// ErrDeliveryCoordinatorAlert never wraps a database error or includes
// metadata. The queue outcome remains committed; only the alert is retried.
var ErrDeliveryCoordinatorAlert = errors.New("backup delivery attention records could not be reconciled")

// DeliveryCoordinator explicitly connects verified backup publication,
// delivery attempts and attention records. It has no worker, timer, network
// constructor or admin wiring. It owns the queue and serializes activation,
// enqueue, tick, reconciliation and disable/close; do not use the queue
// directly once given to the coordinator.
type DeliveryCoordinator struct {
	mu     sync.Mutex
	queue  *DeliveryQueue
	sink   DeliveryAlertSink
	active bool
	closed bool
}

func (*DeliveryCoordinator) Format(s fmt.State, _ rune) {
	_, _ = io.WriteString(s, "[backup delivery coordinator redacted]")
}

// OpenDeliveryCoordinator opens and exclusively owns a durable, disabled
// queue. The directory's lifetime lock excludes another coordinator or queue
// for that directory. Opening neither activates delivery nor emits alerts.
func OpenDeliveryCoordinator(directory string, policy QueuePolicy, sink DeliveryAlertSink) (*DeliveryCoordinator, error) {
	if sink == nil {
		return nil, ErrQueueConfiguration
	}
	queue, err := OpenDeliveryQueue(directory, policy)
	if err != nil {
		return nil, err
	}
	c, err := newDeliveryCoordinator(queue, sink)
	if err != nil {
		_ = queue.Close()
		return nil, err
	}
	return c, nil
}

// newDeliveryCoordinator also lets package tests inspect the real queue
// independently. Production callers go through OpenDeliveryCoordinator.
func newDeliveryCoordinator(queue *DeliveryQueue, sink DeliveryAlertSink) (*DeliveryCoordinator, error) {
	if queue == nil || sink == nil {
		return nil, ErrQueueConfiguration
	}
	queue.mu.Lock()
	defer queue.mu.Unlock()
	if err := queue.available(); err != nil {
		return nil, err
	}
	if queue.active {
		return nil, ErrQueueBusy
	}
	return &DeliveryCoordinator{queue: queue, sink: sink}, nil
}

// Activate is the process-local gate an authorized application caller must
// explicitly invoke. It is not authentication and never requeues suspended
// records, probes, sends or emits alerts on its own.
func (c *DeliveryCoordinator) Activate(sender QueueSender) error {
	if c == nil {
		return ErrQueueClosed
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.closed || c.queue == nil {
		return ErrQueueClosed
	}
	if err := c.queue.Activate(sender); err != nil {
		c.noteQueueFailure(err)
		return err
	}
	c.active = true
	return nil
}

// Disable waits for an in-flight operation and suspends pending work. No
// archive, queue outcome or alert is automatically replayed on reactivation.
func (c *DeliveryCoordinator) Disable() error {
	if c == nil {
		return ErrQueueClosed
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.closed || c.queue == nil {
		return ErrQueueClosed
	}
	c.active = false
	return c.queue.Disable()
}

// Close disables and closes the owned queue. Calling it repeatedly is safe.
func (c *DeliveryCoordinator) Close() error {
	if c == nil {
		return nil
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.closed {
		return nil
	}
	c.active, c.closed = false, true
	if c.queue == nil {
		return nil
	}
	return c.queue.Close()
}

// Enqueue accepts only the internal publication receipt produced by backup
// Create. A disabled coordinator returns before reading or verifying any
// file. Preparation and queue failures must be handled separately from the
// already-completed backup; they neither remove it nor alter its success.
func (c *DeliveryCoordinator) Enqueue(ctx context.Context, r Result) (QueueEntry, error) {
	if c == nil {
		return QueueEntry{}, ErrQueueClosed
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.ready(ctx); err != nil {
		return QueueEntry{}, err
	}
	p, err := r.PrepareDelivery(ctx)
	if err != nil {
		if ctx.Err() != nil {
			return QueueEntry{}, ErrQueueCanceled
		}
		return QueueEntry{}, err
	}
	e, err := c.queue.Enqueue(ctx, p)
	c.noteQueueFailure(err)
	return e, err
}

// Tick drives due deliveries using the caller's explicit clock sample and
// then reconciles committed terminal outcomes. A queue failure skips alert
// emission for this tick; later reconciliation can pick up committed outcomes.
// When only an alert fails, the queue's committed results are still returned.
// No alert write failure triggers a retry of the completed delivery.
func (c *DeliveryCoordinator) Tick(ctx context.Context, now time.Time) ([]QueueEntry, error) {
	if c == nil {
		return nil, ErrQueueClosed
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.ready(ctx); err != nil {
		return nil, err
	}
	done, err := c.queue.RunDue(ctx, now)
	if err != nil {
		c.noteQueueFailure(err)
		return done, err
	}
	return done, c.reconcileAlerts(ctx)
}

// ReconcileAlerts retries attention recording without invoking the sender. A
// call scans a bounded queue ledger (at most queueEntryLimit entries); it may
// offer previously written reasons to the idempotent sink again. No in-memory
// 'already synchronized' flag hides outcomes from a replaced or restored alert
// store. This remains disabled until explicit activation, including on reopen.
func (c *DeliveryCoordinator) ReconcileAlerts(ctx context.Context) error {
	if c == nil {
		return ErrQueueClosed
	}
	c.mu.Lock()
	defer c.mu.Unlock()
	if err := c.ready(ctx); err != nil {
		return err
	}
	return c.reconcileAlerts(ctx)
}

func (c *DeliveryCoordinator) ready(ctx context.Context) error {
	if c.closed || c.queue == nil {
		return ErrQueueClosed
	}
	if !c.active {
		return ErrQueueDisabled
	}
	if ctx == nil {
		return ErrQueueConfiguration
	}
	if ctx.Err() != nil {
		return ErrQueueCanceled
	}
	c.queue.mu.Lock()
	err := c.queueActiveLocked()
	c.queue.mu.Unlock()
	c.noteQueueFailure(err)
	return err
}

func (c *DeliveryCoordinator) queueActiveLocked() error {
	if err := c.queue.available(); err != nil {
		return err
	}
	if !c.queue.active {
		return ErrQueueDisabled
	}
	return nil
}

func (c *DeliveryCoordinator) noteQueueFailure(err error) {
	if errors.Is(err, ErrQueueStore) || errors.Is(err, ErrQueueDisabled) || errors.Is(err, ErrQueueClosed) {
		c.active = false
	}
}

func (c *DeliveryCoordinator) reconcileAlerts(ctx context.Context) error {
	if ctx.Err() != nil {
		return ErrQueueCanceled
	}
	entries, err := c.committedAlertEntries()
	if err != nil {
		c.noteQueueFailure(err)
		return err
	}
	failed := false
	for _, e := range entries {
		if ctx.Err() != nil {
			return ErrQueueCanceled
		}
		if reason := deliveryAttention(e); reason != "" {
			if err := c.sink(ctx, e.Metadata.SHA256, reason); err != nil {
				failed = true
			}
		}
	}
	if ctx.Err() != nil {
		return ErrQueueCanceled
	}
	if failed {
		return ErrDeliveryCoordinatorAlert
	}
	return nil
}

// Snapshot committed terminal records only, while queue health and activation
// are checked under the same mutex. Do not let an out-of-band close/disable or
// failed post-send commit turn into a side-effecting alert scan.
func (c *DeliveryCoordinator) committedAlertEntries() ([]QueueEntry, error) {
	c.queue.mu.Lock()
	defer c.queue.mu.Unlock()
	if err := c.queueActiveLocked(); err != nil {
		return nil, err
	}
	var entries []QueueEntry
	for _, key := range c.queue.keys() {
		e := c.queue.entries[key]
		if deliveryAttention(e) != "" {
			entries = append(entries, e)
		}
	}
	return entries, nil
}

func deliveryAttention(e QueueEntry) alerts.BackupDeliveryReason {
	switch e.Status {
	case QueueMetadataOnly:
		return alerts.BackupDeliveryMetadataOnly
	case QueueFailed:
		switch e.Outcome {
		case "configuration", "chat", "redirect", "migration":
			return alerts.BackupDeliveryConfiguration
		}
		if e.Exhausted {
			return alerts.BackupDeliveryRetryExhausted
		}
		// A generic permanent rejection has no durable status detail that
		// establishes a destination/configuration problem. It remains a
		// failed queue entry; do not guess a reason or persist raw data.
	}
	return ""
}
