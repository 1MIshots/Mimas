package backup

import (
	"context"
	"crypto/rand"
	"fmt"
	"io"
	"math"
	"sync"

	tokencrypto "github.com/1mishots/mimas/panel/internal/crypto"
)

// DeliverySettingsPair is an immutable metadata snapshot, never a token or a
// send grant. TokenRef binds both the credential row and its exact revision.
// Do not return it from a settings HTTP response; no route is registered here.
type DeliverySettingsPair struct {
	Version  DeliveryPairVersion
	ChatID   int64
	TokenRef tokencrypto.TelegramTokenRef
}

func (DeliverySettingsPair) Format(s fmt.State, _ rune) {
	_, _ = io.WriteString(s, "[backup delivery settings pair redacted]")
}

// DeliverySettingsProber must use exactly pair.ChatID and pair.TokenRef for
// the harmless private-chat probe, not fetch a newer ref and label it as this
// pair. A production adapter must use the vault's exact-reference WithToken
// callback, validate the numeric private receipt, and never retain plaintext.
// This contract is deliberately separate from a queue/dispatch interface.
type DeliverySettingsProber interface {
	ProbeDeliverySettings(context.Context, DeliverySettingsPair) error
}

type deliverySettingsChange struct {
	ctx     context.Context
	cancel  context.CancelFunc
	version DeliveryPairVersion
	old     tokencrypto.TelegramTokenRef
}

// DeliverySettings serializes metadata publication with activation revocation.
// It is an in-memory, trusted coordination boundary, not persistent settings,
// a request authenticator, an outbound worker, or a reusable send grant.
// Constructor and Reset start empty and disabled. Nothing opens or resumes a
// queue. Only the trusted application configuration owner may call Configure,
// Disable or Reset; untrusted request fields cannot supply credential refs.
//
// All token writes for this owner must go through ChangeToken. An independent
// writer to the vault would bypass revocation, and is not made safe by this
// contract. Future dispatch needs its own coordinated revocation boundary.
type DeliverySettings struct {
	mu         sync.Mutex
	authorizer DeliveryAdminAuthorizer
	prober     DeliverySettingsProber
	gate       *DeliveryActivation
	pair       DeliverySettingsPair
	pending    *deliverySettingsChange
	writing    *deliverySettingsChange
	used       map[DeliveryPairVersion]struct{}
}

func (*DeliverySettings) Format(s fmt.State, _ rune) {
	_, _ = io.WriteString(s, "[backup delivery settings redacted]")
}

func NewDeliverySettings(authorizer DeliveryAdminAuthorizer, prober DeliverySettingsProber) (*DeliverySettings, error) {
	if nilActivationDependency(authorizer) || nilActivationDependency(prober) {
		return nil, ErrActivationConfiguration
	}
	s := &DeliverySettings{authorizer: authorizer, prober: prober, used: make(map[DeliveryPairVersion]struct{})}
	gate, err := NewDeliveryActivation(authorizer, s)
	if err != nil {
		return nil, ErrActivationConfiguration
	}
	s.gate = gate
	return s, nil
}

func validDeliverySettingsRef(ref tokencrypto.TelegramTokenRef) bool {
	// Match the vault's canonical UUIDv4 contract without resolving a secret.
	if len(ref.ID) != 36 || ref.Revision < 1 {
		return false
	}
	for i, c := range []byte(ref.ID) {
		switch i {
		case 8, 13, 18, 23:
			if c != '-' {
				return false
			}
		default:
			if !(c >= '0' && c <= '9' || c >= 'a' && c <= 'f') {
				return false
			}
		}
	}
	return ref.ID[14] == '4' && (ref.ID[19] == '8' || ref.ID[19] == '9' || ref.ID[19] == 'a' || ref.ID[19] == 'b')
}

func (s *DeliverySettings) freshLocked() (DeliveryPairVersion, error) {
	var v DeliveryPairVersion
	// Standard library randomness only. Retain allocated versions for this
	// owner's lifetime so even an unlucky repeat cannot recycle an old probe.
	if _, err := rand.Read(v[:]); err != nil || v == (DeliveryPairVersion{}) {
		return DeliveryPairVersion{}, ErrActivationConfiguration
	}
	if _, seen := s.used[v]; seen {
		return DeliveryPairVersion{}, ErrActivationConfiguration
	}
	s.used[v] = struct{}{}
	return v, nil
}

func (s *DeliverySettings) invalidateLocked(clearPair bool) {
	s.gate.Reset()
	if s.pending != nil {
		s.pending.cancel()
		s.pending = nil
	}
	if clearPair {
		s.pair = DeliverySettingsPair{}
	}
}

// Configure binds metadata already committed by a trusted settings loader.
// It is NOT a token writer or an HTTP-facing configuration action. Use
// ChangeToken to change the vault: revocation must precede the token write.
// Calling Configure again, including after restoring identical metadata,
// allocates a fresh marker and always leaves delivery disabled. Invalid input
// fails closed, cancels any pending change and clears the previous binding.
func (s *DeliverySettings) Configure(ctx context.Context, chatID int64, ref tokencrypto.TelegramTokenRef) (DeliveryPairVersion, error) {
	if s == nil || ctx == nil {
		return DeliveryPairVersion{}, ErrActivationConfiguration
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.gate == nil {
		return DeliveryPairVersion{}, ErrActivationConfiguration
	}
	s.invalidateLocked(true)
	if s.writing != nil {
		return DeliveryPairVersion{}, ErrActivationBusy
	}
	if ctx.Err() != nil {
		return DeliveryPairVersion{}, ErrActivationCanceled
	}
	if chatID <= 0 || !validDeliverySettingsRef(ref) {
		return DeliveryPairVersion{}, ErrActivationConfiguration
	}
	v, err := s.freshLocked()
	if err != nil {
		return DeliveryPairVersion{}, err
	}
	if err = s.gate.Configure(v); err != nil {
		return DeliveryPairVersion{}, ErrActivationConfiguration
	}
	s.pair = DeliverySettingsPair{Version: v, ChatID: chatID, TokenRef: ref}
	return v, nil
}

// Pair returns the exact currently bound metadata, never an authorization to
// send. It refuses old versions rather than relabelling replacement settings.
func (s *DeliverySettings) Pair(v DeliveryPairVersion) (DeliverySettingsPair, error) {
	if s == nil || v == (DeliveryPairVersion{}) {
		return DeliverySettingsPair{}, ErrActivationConfiguration
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.gate == nil || s.pair.Version != v {
		return DeliverySettingsPair{}, ErrActivationStale
	}
	return s.pair, nil
}

func (s *DeliverySettings) Enable(ctx context.Context, v DeliveryPairVersion) error {
	if s == nil || ctx == nil || v == (DeliveryPairVersion{}) {
		return ErrActivationConfiguration
	}
	s.mu.Lock()
	if s.gate == nil {
		s.mu.Unlock()
		return ErrActivationConfiguration
	}
	if s.pending != nil || s.writing != nil {
		s.mu.Unlock()
		return ErrActivationBusy
	}
	if s.pair.Version != v {
		s.mu.Unlock()
		return ErrActivationStale
	}
	gate := s.gate
	s.mu.Unlock()
	return gate.Enable(ctx, v)
}

func (s *DeliverySettings) EnabledFor(v DeliveryPairVersion) bool {
	if s == nil || v == (DeliveryPairVersion{}) {
		return false
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.gate != nil && s.pending == nil && s.writing == nil && s.pair.Version == v && s.gate.EnabledFor(v)
}

// Disable immediately cancels pending token changes/probes without waiting
// for callbacks. It retains a completed metadata binding for explicit fresh
// activation. Cancellation cannot undo a vault write already in flight.
func (s *DeliverySettings) Disable() {
	if s == nil {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.gate == nil {
		return
	}
	if s.pending != nil {
		s.pending.cancel()
		s.pending = nil
	}
	s.gate.Disable()
}

func (s *DeliverySettings) Reset() {
	if s == nil {
		return
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.gate != nil {
		s.invalidateLocked(true)
	}
}

// ProbeDeliveryPair adapts the activation gate to the exact immutable settings
// snapshot. Callbacks run without a mutex. A stale successful callback cannot
// attest to a replacement pair, even if it ignored cancellation.
func (s *DeliverySettings) ProbeDeliveryPair(ctx context.Context, v DeliveryPairVersion) (DeliveryPairVersion, error) {
	if s == nil || ctx == nil {
		return DeliveryPairVersion{}, ErrActivationConfiguration
	}
	pair, err := s.Pair(v)
	if err != nil {
		return DeliveryPairVersion{}, err
	}
	if ctx.Err() != nil {
		return DeliveryPairVersion{}, ErrActivationCanceled
	}
	if err = s.prober.ProbeDeliverySettings(ctx, pair); err != nil {
		return DeliveryPairVersion{}, ErrActivationProbe
	}
	if ctx.Err() != nil {
		return DeliveryPairVersion{}, ErrActivationCanceled
	}
	if _, err = s.Pair(v); err != nil {
		return DeliveryPairVersion{}, err
	}
	return v, nil
}

// ChangeToken coordinates a trusted vault Create/Rotate callback with settings
// and the gate. expected is zero only for an empty owner. Both non-consuming
// confirmed-Administrator checks use the same request identity and a fresh
// operation marker. Authorization happens before the write and again before
// publishing metadata. Before calling update the old binding is removed and
// disabled. update receives the exact prior ref (zero for initial creation)
// and must use the existing vault's CAS rotation, never expose a token.
//
// A callback failure, cancellation, revoked authorization, Disable, Configure
// or Reset cannot rebind or activate its result. A failed/stale call can still
// have committed ciphertext in the vault: reconcile metadata from trusted
// storage explicitly before retrying, never replay the callback automatically.
// No callbacks hold the mutex, so Disable/Reset do not wait for a stuck write.
// A separate write fence survives invalidation until this operation settles:
// Configure, ChangeToken and Enable fail busy during that interval. This
// prevents rebinding old metadata while a canceled vault write may still commit.
func (s *DeliverySettings) ChangeToken(ctx context.Context, expected DeliveryPairVersion, chatID int64, update func(context.Context, tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error)) (DeliveryPairVersion, error) {
	if s == nil || ctx == nil || update == nil || chatID <= 0 {
		return DeliveryPairVersion{}, ErrActivationConfiguration
	}
	s.mu.Lock()
	if s.gate == nil || s.authorizer == nil {
		s.mu.Unlock()
		return DeliveryPairVersion{}, ErrActivationConfiguration
	}
	if s.pending != nil || s.writing != nil {
		s.mu.Unlock()
		return DeliveryPairVersion{}, ErrActivationBusy
	}
	if s.pair.Version != expected {
		s.mu.Unlock()
		return DeliveryPairVersion{}, ErrActivationStale
	}
	if ctx.Err() != nil {
		s.mu.Unlock()
		return DeliveryPairVersion{}, ErrActivationCanceled
	}
	v, err := s.freshLocked()
	if err != nil {
		s.mu.Unlock()
		return DeliveryPairVersion{}, err
	}
	opCtx, cancel := context.WithCancel(ctx)
	op := &deliverySettingsChange{ctx: opCtx, cancel: cancel, version: v, old: s.pair.TokenRef}
	s.pending = op
	s.mu.Unlock()
	defer s.finishChange(op)
	first := s.authorizer.AuthorizeDeliveryActivation(op.ctx, v)
	s.mu.Lock()
	if err = s.checkChangeLocked(op); err != nil {
		s.mu.Unlock()
		return DeliveryPairVersion{}, err
	}
	if first != nil {
		s.mu.Unlock()
		return DeliveryPairVersion{}, ErrActivationDenied
	}
	s.gate.Reset()
	s.pair = DeliverySettingsPair{}
	s.writing = op
	s.mu.Unlock()
	ref, writeErr := update(op.ctx, op.old)
	s.mu.Lock()
	err = s.checkChangeLocked(op)
	s.mu.Unlock()
	if err != nil {
		return DeliveryPairVersion{}, err
	}
	if writeErr != nil || !validDeliverySettingsRef(ref) || !validDeliverySettingsRotation(op.old, ref) {
		return DeliveryPairVersion{}, ErrActivationConfiguration
	}
	last := s.authorizer.AuthorizeDeliveryActivation(op.ctx, v)
	s.mu.Lock()
	defer s.mu.Unlock()
	if err = s.checkChangeLocked(op); err != nil {
		return DeliveryPairVersion{}, err
	}
	if last != nil {
		return DeliveryPairVersion{}, ErrActivationDenied
	}
	if err = s.gate.Configure(v); err != nil {
		return DeliveryPairVersion{}, ErrActivationConfiguration
	}
	s.pair = DeliverySettingsPair{Version: v, ChatID: chatID, TokenRef: ref}
	return v, nil
}

func (s *DeliverySettings) checkChangeLocked(op *deliverySettingsChange) error {
	if s.pending != op {
		return ErrActivationStale
	}
	if op.ctx.Err() != nil {
		return ErrActivationCanceled
	}
	return nil
}

func (s *DeliverySettings) finishChange(op *deliverySettingsChange) {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.pending == op {
		s.pending = nil
	}
	if s.writing == op {
		s.writing = nil
	}
	op.cancel()
}

// The existing singleton vault can only Create revision 1 or CAS Rotate the
// same row by one revision. A callback cannot install an unrelated row, roll
// back a revision, skip a revision or wrap the counter.
func validDeliverySettingsRotation(old, next tokencrypto.TelegramTokenRef) bool {
	if old == (tokencrypto.TelegramTokenRef{}) {
		return next.Revision == 1
	}
	return next.ID == old.ID && old.Revision < math.MaxInt64 && next.Revision == old.Revision+1
}
