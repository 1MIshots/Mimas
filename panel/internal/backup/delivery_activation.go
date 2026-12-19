package backup

import (
	"context"
	"errors"
	"fmt"
	"io"
	"reflect"
	"sync"
)

// DeliveryPairVersion is a nonsecret, opaque config revision, not a bot
// token, chat ID, token digest or authorization grant. A trusted configuration
// store must allocate a new, nonzero, never-reused value on each token OR chat
// change, even when switching back to a previous pair.
type DeliveryPairVersion [16]byte

func (DeliveryPairVersion) Format(s fmt.State, _ rune) {
	_, _ = io.WriteString(s, "[delivery pair version]")
}

var (
	ErrActivationConfiguration = errors.New("backup delivery activation configuration is invalid")
	ErrActivationDenied        = errors.New("backup delivery activation requires a confirmed Administrator")
	ErrActivationProbe         = errors.New("backup delivery activation could not verify its private chat")
	ErrActivationStale         = errors.New("backup delivery configuration or activation changed")
	ErrActivationBusy          = errors.New("backup delivery is active or activation is in progress")
	ErrActivationCanceled      = errors.New("backup delivery activation was cancelled")
)

// DeliveryAdminAuthorizer checks the current trusted request's authenticated,
// still-confirmed Administrator, never a role or confirmation flag supplied
// by the requester. Both calls for one Enable must refer to the same request
// identity/session. This check must be non-consuming: Enable calls it both
// before the harmless probe and again after it.
type DeliveryAdminAuthorizer interface {
	AuthorizeDeliveryActivation(context.Context, DeliveryPairVersion) error
}

// DeliveryProber must resolve the exact immutable pair designated by version,
// send only the harmless probe, and verify that the result names its exact
// numeric chat ID and private type. A successful receipt attests to the
// observed pair version; merely echoing the requested version is not proof.
// TelegramDeliveryProber implements this boundary for the Telegram client.
type DeliveryProber interface {
	ProbeDeliveryPair(context.Context, DeliveryPairVersion) (DeliveryPairVersion, error)
}

// DeliveryActivation is an in-memory policy gate. Nothing is enabled by
// construction or after Reset. It never stores bot credentials, schedules
// jobs, opens an archive, enables the queue, or resumes restored work.
//
// Future wiring must keep the config mutation and this gate's invalidation
// ordered: disable before replacing/removing a pair, then Configure the fresh
// committed revision. Call Reset at the restore boundary. Only the trusted
// administration path may perform these operations; they do not authenticate
// configuration writers themselves.
type DeliveryActivation struct {
	mu         sync.Mutex
	authorizer DeliveryAdminAuthorizer
	prober     DeliveryProber
	version    DeliveryPairVersion
	pending    *deliveryEnableAttempt
	enabled    bool
}

type deliveryEnableAttempt struct {
	ctx     context.Context
	cancel  context.CancelFunc
	version DeliveryPairVersion
}

func (*DeliveryActivation) Format(s fmt.State, _ rune) {
	_, _ = io.WriteString(s, "[backup delivery activation redacted]")
}

// NewDeliveryActivation constructs a disabled gate and performs no I/O.
func NewDeliveryActivation(authorizer DeliveryAdminAuthorizer, prober DeliveryProber) (*DeliveryActivation, error) {
	if nilActivationDependency(authorizer) || nilActivationDependency(prober) {
		return nil, ErrActivationConfiguration
	}
	return &DeliveryActivation{authorizer: authorizer, prober: prober}, nil
}

// Configure installs a revision, but never authorizes delivery. Even an
// accidental repeat of the same revision disables delivery and invalidates a
// probe in flight. A zero revision fails closed and clears the configuration.
func (a *DeliveryActivation) Configure(version DeliveryPairVersion) error {
	if a == nil {
		return ErrActivationConfiguration
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	a.invalidateLocked()
	a.version = version
	if version == (DeliveryPairVersion{}) || a.authorizer == nil || a.prober == nil {
		return ErrActivationConfiguration
	}
	return nil
}

// Disable invalidates activation and any in-flight attempt, retaining the
// configured version for a later explicitly authorized fresh activation.
func (a *DeliveryActivation) Disable() {
	if a == nil {
		return
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	a.invalidateLocked()
}

// Reset clears the configured revision as well as activation. Use at a restore
// boundary even if the restored configuration claims the same pair revision.
func (a *DeliveryActivation) Reset() {
	if a == nil {
		return
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	a.invalidateLocked()
	a.version = DeliveryPairVersion{}
}

func (a *DeliveryActivation) invalidateLocked() {
	a.enabled = false
	if attempt := a.pending; attempt != nil {
		a.pending = nil
		attempt.cancel()
	}
}

// Enable requires a confirmed Administrator and a successful harmless probe
// for the same configured version. None of the callbacks hold the mutex.
// Disable/Configure/Reset cancel the attempt, and its result cannot enable
// anything afterward, even if a callback ignored cancellation or the same
// revision was configured again. Cancellation cannot undo a probe already
// delivered to Telegram, but that probe contains no backup data.
func (a *DeliveryActivation) Enable(ctx context.Context, version DeliveryPairVersion) error {
	if a == nil || ctx == nil || version == (DeliveryPairVersion{}) {
		return ErrActivationConfiguration
	}
	a.mu.Lock()
	if a.authorizer == nil || a.prober == nil {
		a.mu.Unlock()
		return ErrActivationConfiguration
	}
	if a.version != version {
		a.mu.Unlock()
		return ErrActivationStale
	}
	if ctx.Err() != nil {
		a.mu.Unlock()
		return ErrActivationCanceled
	}
	if a.enabled || a.pending != nil {
		a.mu.Unlock()
		return ErrActivationBusy
	}
	attemptCtx, cancel := context.WithCancel(ctx)
	attempt := &deliveryEnableAttempt{ctx: attemptCtx, cancel: cancel, version: version}
	a.pending = attempt
	a.mu.Unlock()
	defer a.finish(attempt)

	first := a.authorizer.AuthorizeDeliveryActivation(attemptCtx, version)
	if err := a.check(attempt); err != nil {
		return err
	}
	if first != nil {
		return ErrActivationDenied
	}
	observed, probeErr := a.prober.ProbeDeliveryPair(attemptCtx, version)
	if err := a.check(attempt); err != nil {
		return err
	}
	if probeErr != nil || observed != version {
		return ErrActivationProbe
	}
	last := a.authorizer.AuthorizeDeliveryActivation(attemptCtx, version)
	a.mu.Lock()
	defer a.mu.Unlock()
	if err := a.checkLocked(attempt); err != nil {
		return err
	}
	if last != nil {
		return ErrActivationDenied
	}
	a.enabled = true
	return nil
}

func (a *DeliveryActivation) finish(attempt *deliveryEnableAttempt) {
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.pending == attempt {
		a.pending = nil
	}
	attempt.cancel()
}

func (a *DeliveryActivation) check(attempt *deliveryEnableAttempt) error {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.checkLocked(attempt)
}

func (a *DeliveryActivation) checkLocked(attempt *deliveryEnableAttempt) error {
	if a.pending != attempt || a.version != attempt.version {
		return ErrActivationStale
	}
	if attempt.ctx.Err() != nil {
		return ErrActivationCanceled
	}
	return nil
}

// EnabledFor is a current-state query, not a reusable send grant. Future
// worker wiring must coordinate dispatch and configuration invalidation and
// use the exact pair for this revision, never look up an unrelated pair after
// checking. This isolated gate does not start, resume or relabel queued work.
func (a *DeliveryActivation) EnabledFor(version DeliveryPairVersion) bool {
	if a == nil || version == (DeliveryPairVersion{}) {
		return false
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.enabled && a.version == version
}

func nilActivationDependency(v any) bool {
	if v == nil {
		return true
	}
	switch value := reflect.ValueOf(v); value.Kind() {
	case reflect.Chan, reflect.Func, reflect.Interface, reflect.Map, reflect.Pointer, reflect.Slice:
		return value.IsNil()
	default:
		return false
	}
}
