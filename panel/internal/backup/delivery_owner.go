package backup

import (
	"context"
	"crypto/rand"
	"errors"
	"fmt"
	"io"
	"math"
	"sync"

	tokencrypto "github.com/1mishots/mimas/panel/internal/crypto"
)

var ErrDeliveryLifecycleMetadata = errors.New("backup delivery metadata operation did not complete")

// DeliveryLifecycleMetadataStore is exclusively owned by one lifecycle owner.
// Implementations must preserve DeliveryMetadataStore's exact-reference CAS and
// consistent Read contract. They must not call back into the owner. An error
// may mean a write committed; the owner never retries a write or reconciles it
// implicitly. No ciphertext or plaintext token crosses this interface.
type DeliveryLifecycleMetadataStore interface {
	Read(context.Context) (DeliveryMetadataSnapshot, error)
	Set(context.Context, int64, DeliveryRestoreMetadata) (DeliveryMetadataSnapshot, error)
	Clear(context.Context, int64) (DeliveryMetadataSnapshot, error)
}

var _ DeliveryLifecycleMetadataStore = (*DeliveryMetadataStore)(nil)

// DeliveryLifecycleState is only a disabled configuration observation, never
// an activation or send grant. Revision is a metadata CAS revision, not an
// anti-rollback guarantee across full database restoration.
type DeliveryLifecycleState struct {
	Version    DeliveryPairVersion
	Revision   int64
	Configured bool
}

func (DeliveryLifecycleState) Format(s fmt.State, _ rune) {
	_, _ = io.WriteString(s, "[backup delivery lifecycle state redacted]")
}

type deliveryLifecycleOperation struct {
	ctx    context.Context
	cancel context.CancelFunc
	marker DeliveryPairVersion
	valid  bool
}

// DeliveryLifecycleOwner coordinates trusted configuration writes with an
// isolated restore boundary. It exposes NO activation, dispatch, token read,
// worker or route. Before any store/vault callback the old binding is revoked
// and queue Disable has succeeded. All writers, the queue and these settings
// must be exclusively owned: direct writes/reactivation bypass this contract.
//
// Vault and metadata writes remain separate transactions. A failed operation
// may have committed either; it leaves settings empty and requires a separate
// explicit Load or repair, never automatic replay. Successful operations load
// only the exact observed metadata into a fresh DISABLED binding. An external
// rotation can invalidate even a successful SQL snapshot immediately afterward.
// Reset cancels callbacks but cannot undo committed writes or an ongoing due
// batch. A canceled operation retains its busy fence until its callbacks exit.
type DeliveryLifecycleOwner struct {
	mu         sync.Mutex
	boundary   *DeliveryRestoreBoundary
	store      DeliveryLifecycleMetadataStore
	authorizer DeliveryAdminAuthorizer
	operation  *deliveryLifecycleOperation
	barriers   int
}

func (*DeliveryLifecycleOwner) Format(s fmt.State, _ rune) {
	_, _ = io.WriteString(s, "[backup delivery lifecycle owner redacted]")
}

func NewDeliveryLifecycleOwner(authorizer DeliveryAdminAuthorizer, prober DeliverySettingsProber, queue DeliveryQueueSuspender, store DeliveryLifecycleMetadataStore) (*DeliveryLifecycleOwner, error) {
	if nilActivationDependency(store) {
		return nil, ErrActivationConfiguration
	}
	b, err := NewDeliveryRestoreBoundary(authorizer, prober, queue)
	if err != nil {
		return nil, err
	}
	return &DeliveryLifecycleOwner{boundary: b, store: store, authorizer: authorizer}, nil
}

func (o *DeliveryLifecycleOwner) begin(ctx context.Context, write bool) (*deliveryLifecycleOperation, error) {
	if o == nil || ctx == nil {
		return nil, ErrActivationConfiguration
	}
	o.mu.Lock()
	defer o.mu.Unlock()
	if o.boundary == nil || nilActivationDependency(o.store) || nilActivationDependency(o.authorizer) {
		return nil, ErrActivationConfiguration
	}
	if o.operation != nil || o.barriers != 0 {
		return nil, ErrActivationBusy
	}
	var marker DeliveryPairVersion
	if write {
		// The nonce correlates checks for this operation; it is not a gate
		// version or reusable grant. Pointer/context identity fences callbacks,
		// not this nonce, so no additional lifetime marker map is needed.
		if _, err := rand.Read(marker[:]); err != nil || marker == (DeliveryPairVersion{}) {
			return nil, ErrActivationConfiguration
		}
	}
	opCtx, cancel := context.WithCancel(ctx)
	op := &deliveryLifecycleOperation{ctx: opCtx, cancel: cancel, marker: marker, valid: true}
	o.operation = op
	return op, nil
}

func (o *DeliveryLifecycleOwner) check(op *deliveryLifecycleOperation) error {
	o.mu.Lock()
	defer o.mu.Unlock()
	if o.operation != op || !op.valid {
		return ErrActivationStale
	}
	if op.ctx.Err() != nil {
		return ErrActivationCanceled
	}
	return nil
}

func (o *DeliveryLifecycleOwner) authorize(op *deliveryLifecycleOperation) error {
	if err := o.check(op); err != nil {
		return err
	}
	err := o.authorizer.AuthorizeDeliveryActivation(op.ctx, op.marker)
	if stale := o.check(op); stale != nil {
		return stale
	}
	if err != nil {
		return ErrActivationDenied
	}
	return nil
}

// run uses the existing boundary's revoke -> successful Disable -> callback ->
// disabled publication order. The empty state is deliberate and never produces
// an invalid or reusable pair. All callbacks run without the owner's mutex.
func (o *DeliveryLifecycleOwner) run(ctx context.Context, write bool, action func(*deliveryLifecycleOperation) (DeliveryMetadataSnapshot, error)) (DeliveryLifecycleState, error) {
	op, err := o.begin(ctx, write)
	if err != nil {
		return DeliveryLifecycleState{}, err
	}
	defer func() {
		o.mu.Lock()
		if o.operation == op {
			o.operation = nil
		}
		op.cancel()
		o.mu.Unlock()
	}()
	var snapshot DeliveryMetadataSnapshot
	var actionErr error
	empty := false
	v, err := o.boundary.Load(op.ctx, func(context.Context) (DeliveryRestoreMetadata, error) {
		if actionErr = o.check(op); actionErr != nil {
			return DeliveryRestoreMetadata{}, actionErr
		}
		snapshot, actionErr = action(op)
		if actionErr != nil {
			return DeliveryRestoreMetadata{}, actionErr
		}
		if actionErr = o.check(op); actionErr != nil {
			return DeliveryRestoreMetadata{}, actionErr
		}
		if !validLifecycleSnapshot(snapshot) {
			actionErr = ErrDeliveryLifecycleMetadata
			return DeliveryRestoreMetadata{}, actionErr
		}
		if !snapshot.Configured {
			empty = true
			return DeliveryRestoreMetadata{}, ErrDeliveryLifecycleMetadata
		}
		if !snapshot.TokenCurrent {
			actionErr = ErrDeliveryLifecycleMetadata
			return DeliveryRestoreMetadata{}, actionErr
		}
		return snapshot.Metadata, nil
	})
	if stale := o.check(op); stale != nil {
		return DeliveryLifecycleState{}, stale
	}
	if actionErr != nil {
		return DeliveryLifecycleState{}, actionErr
	}
	if empty && err == ErrDeliveryRestoreLoad {
		return DeliveryLifecycleState{Revision: snapshot.Revision}, nil
	}
	if err != nil {
		return DeliveryLifecycleState{}, err
	}
	return DeliveryLifecycleState{Version: v, Revision: snapshot.Revision, Configured: true}, nil
}

func validLifecycleSnapshot(s DeliveryMetadataSnapshot) bool {
	if s.Revision < 0 {
		return false
	}
	if !s.Configured {
		return !s.TokenCurrent && s.Metadata == (DeliveryRestoreMetadata{})
	}
	return s.Revision > 0 && s.Metadata.ChatID > 0 && validDeliverySettingsRef(s.Metadata.TokenRef)
}

func (o *DeliveryLifecycleOwner) read(op *deliveryLifecycleOperation) (DeliveryMetadataSnapshot, error) {
	if err := o.check(op); err != nil {
		return DeliveryMetadataSnapshot{}, err
	}
	s, err := o.store.Read(op.ctx)
	if stale := o.check(op); stale != nil {
		return DeliveryMetadataSnapshot{}, stale
	}
	if err != nil || !validLifecycleSnapshot(s) {
		return DeliveryMetadataSnapshot{}, ErrDeliveryLifecycleMetadata
	}
	return s, nil
}

// Load is explicit trusted startup/reconciliation, not a credential write or
// request-facing configuration operation. Empty storage is a valid disabled
// state; a configured stale token ref fails closed, never substitutes a newer
// token. It never follows a failed write automatically.
func (o *DeliveryLifecycleOwner) Load(ctx context.Context) (DeliveryLifecycleState, error) {
	return o.run(ctx, false, o.read)
}

func validLifecycleExpected(expected int64) bool { return expected >= 0 && expected < math.MaxInt64 }

func (o *DeliveryLifecycleOwner) expected(op *deliveryLifecycleOperation, expected int64) (DeliveryMetadataSnapshot, error) {
	if !validLifecycleExpected(expected) {
		return DeliveryMetadataSnapshot{}, ErrActivationConfiguration
	}
	s, err := o.read(op)
	if err != nil {
		return DeliveryMetadataSnapshot{}, err
	}
	if s.Revision != expected {
		return DeliveryMetadataSnapshot{}, ErrDeliveryMetadataConflict
	}
	return s, nil
}

func (o *DeliveryLifecycleOwner) commit(op *deliveryLifecycleOperation, expected int64, metadata DeliveryRestoreMetadata, clear bool) (DeliveryMetadataSnapshot, error) {
	if err := o.check(op); err != nil {
		return DeliveryMetadataSnapshot{}, err
	}
	var saved DeliveryMetadataSnapshot
	var err error
	if clear {
		saved, err = o.store.Clear(op.ctx, expected)
	} else {
		saved, err = o.store.Set(op.ctx, expected, metadata)
	}
	if stale := o.check(op); stale != nil {
		return DeliveryMetadataSnapshot{}, stale
	}
	if err != nil {
		if errors.Is(err, ErrDeliveryMetadataConflict) {
			return DeliveryMetadataSnapshot{}, ErrDeliveryMetadataConflict
		}
		return DeliveryMetadataSnapshot{}, ErrDeliveryLifecycleMetadata
	}
	if !validLifecycleSnapshot(saved) || saved.Revision != expected+1 || saved.Configured == clear || (!clear && (!saved.TokenCurrent || saved.Metadata != metadata)) {
		return DeliveryMetadataSnapshot{}, ErrDeliveryLifecycleMetadata
	}
	if err = o.authorize(op); err != nil {
		return DeliveryMetadataSnapshot{}, err
	}
	// Verify exactly the committed tuple/revision; do not silently load another
	// writer's replacement. This read is not a cross-store transaction guarantee.
	observed, err := o.read(op)
	if err != nil {
		return DeliveryMetadataSnapshot{}, err
	}
	if observed != saved {
		return DeliveryMetadataSnapshot{}, ErrDeliveryLifecycleMetadata
	}
	return observed, nil
}

// Set binds trusted already-committed credential metadata after two existing
// non-consuming confirmed-Administrator checks on the same operation context.
// A stale saved reference may be explicitly repaired, but the requested exact
// reference must be current according to the metadata store's CAS contract.
func (o *DeliveryLifecycleOwner) Set(ctx context.Context, expected int64, metadata DeliveryRestoreMetadata) (DeliveryLifecycleState, error) {
	return o.run(ctx, true, func(op *deliveryLifecycleOperation) (DeliveryMetadataSnapshot, error) {
		if !validLifecycleExpected(expected) || metadata.ChatID <= 0 || !validDeliverySettingsRef(metadata.TokenRef) {
			return DeliveryMetadataSnapshot{}, ErrActivationConfiguration
		}
		if err := o.authorize(op); err != nil {
			return DeliveryMetadataSnapshot{}, err
		}
		if _, err := o.expected(op, expected); err != nil {
			return DeliveryMetadataSnapshot{}, err
		}
		return o.commit(op, expected, metadata, false)
	})
}

// Clear persists an empty tuple with a monotonically advanced CAS revision.
// It revokes memory first, even if authorization or the store subsequently
// fails; it does not delete a token or retry an uncertain database operation.
func (o *DeliveryLifecycleOwner) Clear(ctx context.Context, expected int64) (DeliveryLifecycleState, error) {
	return o.run(ctx, true, func(op *deliveryLifecycleOperation) (DeliveryMetadataSnapshot, error) {
		if !validLifecycleExpected(expected) {
			return DeliveryMetadataSnapshot{}, ErrActivationConfiguration
		}
		if err := o.authorize(op); err != nil {
			return DeliveryMetadataSnapshot{}, err
		}
		if _, err := o.expected(op, expected); err != nil {
			return DeliveryMetadataSnapshot{}, err
		}
		return o.commit(op, expected, DeliveryRestoreMetadata{}, true)
	})
}

// ChangeToken invokes a trusted vault Create/Rotate callback EXACTLY ONCE with
// the exact prior reference (zero only for empty metadata). The callback must
// use the existing vault CAS and never return/store plaintext here. A stale
// prior ref cannot be rotated through this method. Authorization is checked
// before the vault, after it and after metadata persistence. Any callback error,
// invalid rotation, cancellation, Reset or ambiguous commit leaves no binding.
func (o *DeliveryLifecycleOwner) ChangeToken(ctx context.Context, expected int64, chatID int64, update func(context.Context, tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error)) (DeliveryLifecycleState, error) {
	return o.run(ctx, true, func(op *deliveryLifecycleOperation) (DeliveryMetadataSnapshot, error) {
		if !validLifecycleExpected(expected) || chatID <= 0 || update == nil {
			return DeliveryMetadataSnapshot{}, ErrActivationConfiguration
		}
		if err := o.authorize(op); err != nil {
			return DeliveryMetadataSnapshot{}, err
		}
		old, err := o.expected(op, expected)
		if err != nil {
			return DeliveryMetadataSnapshot{}, err
		}
		if old.Configured && !old.TokenCurrent {
			return DeliveryMetadataSnapshot{}, ErrDeliveryLifecycleMetadata
		}
		if err := o.check(op); err != nil {
			return DeliveryMetadataSnapshot{}, err
		}
		next, err := update(op.ctx, old.Metadata.TokenRef)
		if stale := o.check(op); stale != nil {
			return DeliveryMetadataSnapshot{}, stale
		}
		if err != nil || !validDeliverySettingsRef(next) || !validDeliverySettingsRotation(old.Metadata.TokenRef, next) {
			return DeliveryMetadataSnapshot{}, ErrDeliveryLifecycleMetadata
		}
		if err = o.authorize(op); err != nil {
			return DeliveryMetadataSnapshot{}, err
		}
		return o.commit(op, expected, DeliveryRestoreMetadata{ChatID: chatID, TokenRef: next}, false)
	})
}

// Reset revokes immediately and waits for queue Disable, not for callbacks.
// New operations remain fenced until both this barrier and any stale callback
// finish. A send/batch already started is not undone by this method.
func (o *DeliveryLifecycleOwner) Reset() error {
	if o == nil {
		return ErrActivationConfiguration
	}
	o.mu.Lock()
	if o.boundary == nil {
		o.mu.Unlock()
		return ErrActivationConfiguration
	}
	if op := o.operation; op != nil {
		op.valid = false
		op.cancel()
	}
	o.barriers++
	o.mu.Unlock()
	err := o.boundary.Reset()
	o.mu.Lock()
	o.barriers--
	o.mu.Unlock()
	return err
}

// Pair observes only the owner's disabled binding, not permission to send.
func (o *DeliveryLifecycleOwner) Pair(v DeliveryPairVersion) (DeliverySettingsPair, error) {
	if o == nil {
		return DeliverySettingsPair{}, ErrActivationConfiguration
	}
	o.mu.Lock()
	defer o.mu.Unlock()
	if o.boundary == nil {
		return DeliverySettingsPair{}, ErrActivationConfiguration
	}
	if o.operation != nil || o.barriers != 0 {
		return DeliverySettingsPair{}, ErrActivationBusy
	}
	return o.boundary.Pair(v)
}
