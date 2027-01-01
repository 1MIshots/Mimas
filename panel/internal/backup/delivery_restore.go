package backup

import (
	"context"
	"errors"
	"fmt"
	"io"
	"sync"

	tokencrypto "github.com/1mishots/mimas/panel/internal/crypto"
)

var (
	ErrDeliveryRestoreLoad    = errors.New("backup delivery metadata could not be loaded")
	ErrDeliveryRestoreSuspend = errors.New("backup delivery queue could not be suspended")
)

// DeliveryRestoreMetadata is a trusted, consistent metadata snapshot. It has no
// token, enabled flag, queued archive, or reusable activation version. A loader
// must read chat and exact credential reference from the same committed state.
// This type is not an HTTP request or response and is never persisted here.
type DeliveryRestoreMetadata struct {
	ChatID   int64
	TokenRef tokencrypto.TelegramTokenRef
}

func (DeliveryRestoreMetadata) Format(s fmt.State, _ rune) {
	_, _ = io.WriteString(s, "[backup delivery restore metadata redacted]")
}

// DeliveryRestoreLoader only reads committed metadata; it must not rotate a
// token, activate a queue or send. It must honor cancellation where possible.
// Late results cannot publish even when a loader ignores cancellation.
type DeliveryRestoreLoader func(context.Context) (DeliveryRestoreMetadata, error)

// DeliveryQueueSuspender must stop accepting new work and suspend pending
// snapshots before returning nil, as DeliveryQueue/DeliveryCoordinator.Disable
// do. It may wait for an ongoing operation, including a complete due batch.
// It must not call back into the boundary. An error is never evidence that
// suspension completed.
type DeliveryQueueSuspender interface {
	Disable() error
}

type deliveryRestoreLoad struct {
	ctx    context.Context
	cancel context.CancelFunc
}

// DeliveryRestoreBoundary owns an isolated settings gate and coordinates its
// trusted reload/reset with queue suspension. It does NOT dispatch, activate a
// queue, stop an external worker, write metadata, or register application routes.
// All activation of these settings must go through this boundary; the lifecycle
// owner must exclusively own the supplied queue and prevent direct reactivation
// or dispatch outside its own separately verified worker contract.
//
// Revocation happens before waiting for a queue or loader. Suspension cannot
// undo a send already started (nor roll back a delivered message). An ongoing
// queue operation can finish its whole due batch while Disable waits. The barrier
// only certifies that Disable returned successfully, not exactly-once delivery.
// Constructor, Load and Reset may block waiting for Disable. Reset cancels a
// stale loader immediately, but Load/Enable remain fenced until it returns.
type DeliveryRestoreBoundary struct {
	mu       sync.Mutex
	settings *DeliverySettings
	queue    DeliveryQueueSuspender
	version  DeliveryPairVersion
	pending  *deliveryRestoreLoad
	loading  *deliveryRestoreLoad
	barriers int
}

func (*DeliveryRestoreBoundary) Format(s fmt.State, _ rune) {
	_, _ = io.WriteString(s, "[backup delivery restore boundary redacted]")
}

// NewDeliveryRestoreBoundary creates disabled settings and synchronously
// suspends the exclusively owned queue. Nothing probes or sends. If Disable
// fails, no usable boundary is returned and no claim of suspension is made.
func NewDeliveryRestoreBoundary(authorizer DeliveryAdminAuthorizer, prober DeliverySettingsProber, queue DeliveryQueueSuspender) (*DeliveryRestoreBoundary, error) {
	if nilActivationDependency(queue) {
		return nil, ErrActivationConfiguration
	}
	settings, err := NewDeliverySettings(authorizer, prober)
	if err != nil {
		return nil, err
	}
	if err := queue.Disable(); err != nil {
		return nil, ErrDeliveryRestoreSuspend
	}
	return &DeliveryRestoreBoundary{settings: settings, queue: queue}, nil
}

// Load revokes the old binding, suspends the queue, then calls a trusted loader.
// Successful loading allocates a fresh pair version, ALWAYS disabled. This also
// applies to identical/restored metadata. No snapshots are re-enqueued. Failure
// leaves the binding empty; raw loader/queue errors are never returned.
func (b *DeliveryRestoreBoundary) Load(ctx context.Context, loader DeliveryRestoreLoader) (DeliveryPairVersion, error) {
	if b == nil {
		return DeliveryPairVersion{}, ErrActivationConfiguration
	}
	if ctx == nil || loader == nil {
		if err := b.Reset(); err != nil {
			return DeliveryPairVersion{}, err
		}
		return DeliveryPairVersion{}, ErrActivationConfiguration
	}
	b.mu.Lock()
	if b.settings == nil || nilActivationDependency(b.queue) {
		b.mu.Unlock()
		return DeliveryPairVersion{}, ErrActivationConfiguration
	}
	if b.loading != nil || b.barriers != 0 {
		b.mu.Unlock()
		return DeliveryPairVersion{}, ErrActivationBusy
	}
	b.version = DeliveryPairVersion{}
	b.settings.Reset()
	opCtx, cancel := context.WithCancel(ctx)
	op := &deliveryRestoreLoad{ctx: opCtx, cancel: cancel}
	b.loading, b.pending = op, op
	b.mu.Unlock()
	defer b.finish(op)
	// Even a canceled request must finish suspension after revoking the binding.
	if err := b.queue.Disable(); err != nil {
		return DeliveryPairVersion{}, ErrDeliveryRestoreSuspend
	}
	b.mu.Lock()
	err := b.checkLocked(op)
	b.mu.Unlock()
	if err != nil {
		return DeliveryPairVersion{}, err
	}
	metadata, loadErr := loader(op.ctx)
	b.mu.Lock()
	defer b.mu.Unlock()
	if err := b.checkLocked(op); err != nil {
		return DeliveryPairVersion{}, err
	}
	if loadErr != nil {
		return DeliveryPairVersion{}, ErrDeliveryRestoreLoad
	}
	v, err := b.settings.Configure(op.ctx, metadata.ChatID, metadata.TokenRef)
	if err != nil {
		return DeliveryPairVersion{}, err
	}
	b.version = v
	return v, nil
}

func (b *DeliveryRestoreBoundary) checkLocked(op *deliveryRestoreLoad) error {
	if b.pending != op {
		return ErrActivationStale
	}
	if op.ctx.Err() != nil {
		return ErrActivationCanceled
	}
	return nil
}

func (b *DeliveryRestoreBoundary) finish(op *deliveryRestoreLoad) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.pending == op {
		b.pending = nil
	}
	if b.loading == op {
		b.loading = nil
	}
	op.cancel()
}

// Reset revokes and clears metadata before waiting for queue suspension. A
// canceled loader still owns its fence until it exits; Reset does not wait for
// that callback. It does wait for Disable, possibly an in-flight operation/batch.
func (b *DeliveryRestoreBoundary) Reset() error {
	if b == nil {
		return ErrActivationConfiguration
	}
	b.mu.Lock()
	if b.settings == nil || nilActivationDependency(b.queue) {
		b.mu.Unlock()
		return ErrActivationConfiguration
	}
	b.version = DeliveryPairVersion{}
	b.settings.Reset()
	if b.pending != nil {
		b.pending.cancel()
		b.pending = nil
	}
	b.barriers++
	b.mu.Unlock()
	err := b.queue.Disable()
	b.mu.Lock()
	b.barriers--
	b.mu.Unlock()
	if err != nil {
		return ErrDeliveryRestoreSuspend
	}
	return nil
}

// Enable authorizes only the settings gate, not the queue. The same full
// Administrator checks and harmless exact-pair probe apply as DeliverySettings.
func (b *DeliveryRestoreBoundary) Enable(ctx context.Context, v DeliveryPairVersion) error {
	if b == nil || ctx == nil || v == (DeliveryPairVersion{}) {
		return ErrActivationConfiguration
	}
	b.mu.Lock()
	if b.settings == nil {
		b.mu.Unlock()
		return ErrActivationConfiguration
	}
	if b.loading != nil || b.barriers != 0 {
		b.mu.Unlock()
		return ErrActivationBusy
	}
	if b.version != v {
		b.mu.Unlock()
		return ErrActivationStale
	}
	s := b.settings
	b.mu.Unlock()
	return s.Enable(ctx, v)
}

func (b *DeliveryRestoreBoundary) Pair(v DeliveryPairVersion) (DeliverySettingsPair, error) {
	if b == nil || v == (DeliveryPairVersion{}) {
		return DeliverySettingsPair{}, ErrActivationConfiguration
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.settings == nil {
		return DeliverySettingsPair{}, ErrActivationConfiguration
	}
	if b.loading != nil || b.barriers != 0 {
		return DeliverySettingsPair{}, ErrActivationBusy
	}
	if b.version != v {
		return DeliverySettingsPair{}, ErrActivationStale
	}
	return b.settings.Pair(v)
}

// EnabledFor is only a current-state query, NEVER a reusable dispatch grant.
func (b *DeliveryRestoreBoundary) EnabledFor(v DeliveryPairVersion) bool {
	if b == nil || v == (DeliveryPairVersion{}) {
		return false
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.settings != nil && b.loading == nil && b.barriers == 0 && b.version == v && b.settings.EnabledFor(v)
}
