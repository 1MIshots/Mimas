package backup

import (
	"context"
	"errors"
	"fmt"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	tokencrypto "github.com/1mishots/mimas/panel/internal/crypto"
)

type ownerUnitStore struct {
	mu                  sync.Mutex
	snapshot            DeliveryMetadataSnapshot
	read                func(context.Context) (DeliveryMetadataSnapshot, error)
	set                 func(context.Context, int64, DeliveryRestoreMetadata) (DeliveryMetadataSnapshot, error)
	clear               func(context.Context, int64) (DeliveryMetadataSnapshot, error)
	reads, sets, clears int
}

func (s *ownerUnitStore) Read(ctx context.Context) (DeliveryMetadataSnapshot, error) {
	s.mu.Lock()
	s.reads++
	f := s.read
	v := s.snapshot
	s.mu.Unlock()
	if f != nil {
		return f(ctx)
	}
	return v, nil
}
func (s *ownerUnitStore) Set(ctx context.Context, r int64, m DeliveryRestoreMetadata) (DeliveryMetadataSnapshot, error) {
	s.mu.Lock()
	s.sets++
	f := s.set
	if f != nil {
		s.mu.Unlock()
		return f(ctx, r, m)
	}
	defer s.mu.Unlock()
	if r != s.snapshot.Revision {
		return DeliveryMetadataSnapshot{}, ErrDeliveryMetadataConflict
	}
	s.snapshot = DeliveryMetadataSnapshot{Revision: r + 1, Configured: true, TokenCurrent: true, Metadata: m}
	return s.snapshot, nil
}
func (s *ownerUnitStore) Clear(ctx context.Context, r int64) (DeliveryMetadataSnapshot, error) {
	s.mu.Lock()
	s.clears++
	f := s.clear
	if f != nil {
		s.mu.Unlock()
		return f(ctx, r)
	}
	defer s.mu.Unlock()
	if r != s.snapshot.Revision {
		return DeliveryMetadataSnapshot{}, ErrDeliveryMetadataConflict
	}
	s.snapshot = DeliveryMetadataSnapshot{Revision: r + 1}
	return s.snapshot, nil
}
func ownerUnitNew(t *testing.T, store DeliveryLifecycleMetadataStore, auth DeliveryAdminAuthorizer, queue DeliveryQueueSuspender) *DeliveryLifecycleOwner {
	t.Helper()
	o, err := NewDeliveryLifecycleOwner(auth, settingsUnitProbe(func(context.Context, DeliverySettingsPair) error { return nil }), queue, store)
	if err != nil {
		t.Fatal(err)
	}
	return o
}
func ownerUnitAllow(ctx context.Context, _ DeliveryPairVersion) error { return ctx.Err() }
func ownerUnitMetadata() DeliveryRestoreMetadata {
	return DeliveryRestoreMetadata{ChatID: 270001, TokenRef: settingsUnitRef(1)}
}
func ownerUnitSeed() *ownerUnitStore {
	return &ownerUnitStore{snapshot: DeliveryMetadataSnapshot{Revision: 8, Configured: true, TokenCurrent: true, Metadata: ownerUnitMetadata()}}
}
func ownerUnitDefault(t *testing.T, s *ownerUnitStore) *DeliveryLifecycleOwner {
	return ownerUnitNew(t, s, activationTestAuth(ownerUnitAllow), restoreUnitQueue(func() error { return nil }))
}

func TestDeliveryLifecycleConstructorContract(t *testing.T) {
	a := activationTestAuth(ownerUnitAllow)
	p := settingsUnitProbe(func(context.Context, DeliverySettingsPair) error { return nil })
	var calls int
	q := restoreUnitQueue(func() error { calls++; return nil })
	var typedNil *ownerUnitStore
	for _, s := range []DeliveryLifecycleMetadataStore{nil, typedNil} {
		if o, err := NewDeliveryLifecycleOwner(a, p, q, s); o != nil || err != ErrActivationConfiguration {
			t.Fatal("nil store accepted")
		}
	}
	if calls != 0 {
		t.Fatal("invalid dependency caused suspension")
	}
	if o, err := NewDeliveryLifecycleOwner(nil, p, q, &ownerUnitStore{}); o != nil || err != ErrActivationConfiguration {
		t.Fatal("nil auth accepted")
	}
	if o, err := NewDeliveryLifecycleOwner(a, p, restoreUnitQueue(func() error { return errors.New("synthetic secret") }), &ownerUnitStore{}); o != nil || err != ErrDeliveryRestoreSuspend {
		t.Fatal("suspension failure not safe")
	}
	o := ownerUnitNew(t, &ownerUnitStore{}, a, q)
	if o == nil || calls != 1 {
		t.Fatal("constructor didn't suspend exactly once")
	}
}
func TestDeliveryLifecycleLoadFreshDisabledAndEmpty(t *testing.T) {
	s := ownerUnitSeed()
	o := ownerUnitDefault(t, s)
	first, err := o.Load(t.Context())
	if err != nil || !first.Configured || first.Revision != 8 || first.Version == (DeliveryPairVersion{}) {
		t.Fatal("load failed", err)
	}
	pair, err := o.Pair(first.Version)
	if err != nil || pair.ChatID != 270001 || pair.TokenRef != settingsUnitRef(1) || o.boundary.EnabledFor(first.Version) {
		t.Fatal("wrong pair or enabled")
	}
	second, err := o.Load(t.Context())
	if err != nil || second.Version == first.Version {
		t.Fatal("fresh marker not allocated")
	}
	if _, err = o.Pair(first.Version); err != ErrActivationStale {
		t.Fatal("stale marker accepted")
	}
	s.mu.Lock()
	s.snapshot = DeliveryMetadataSnapshot{Revision: 9}
	s.mu.Unlock()
	empty, err := o.Load(t.Context())
	if err != nil || empty != (DeliveryLifecycleState{Revision: 9}) {
		t.Fatal("empty state not disabled", err)
	}
}
func TestDeliveryLifecycleSetAndClearCAS(t *testing.T) {
	s := &ownerUnitStore{}
	var auth atomic.Int32
	o := ownerUnitNew(t, s, activationTestAuth(func(context.Context, DeliveryPairVersion) error { auth.Add(1); return nil }), restoreUnitQueue(func() error { return nil }))
	state, err := o.Set(t.Context(), 0, ownerUnitMetadata())
	if err != nil || state.Revision != 1 || !state.Configured || auth.Load() != 2 {
		t.Fatal("Set didn't check twice", err)
	}
	if o.boundary.EnabledFor(state.Version) {
		t.Fatal("Set enabled")
	}
	if got, err := o.Clear(t.Context(), 0); err != ErrDeliveryMetadataConflict || got != (DeliveryLifecycleState{}) {
		t.Fatal("stale CAS accepted")
	}
	clear, err := o.Clear(t.Context(), 1)
	if err != nil || clear != (DeliveryLifecycleState{Revision: 2}) {
		t.Fatal("Clear didn't advance", err)
	}
	if _, err = o.Pair(state.Version); err != ErrActivationStale {
		t.Fatal("clear retained old pair")
	}
	if s.sets != 1 || s.clears != 1 {
		t.Fatal("unexpected write retries")
	}
}
func TestDeliveryLifecycleInvalidInputNeverWrites(t *testing.T) {
	for _, kind := range []string{"revision", "metadata", "nil update", "bad chat"} {
		t.Run(kind, func(t *testing.T) {
			s := ownerUnitSeed()
			o := ownerUnitDefault(t, s)
			old, err := o.Load(t.Context())
			if err != nil {
				t.Fatal(err)
			}
			var got DeliveryLifecycleState
			switch kind {
			case "revision":
				got, err = o.Clear(t.Context(), -1)
			case "metadata":
				got, err = o.Set(t.Context(), 8, DeliveryRestoreMetadata{})
			case "nil update":
				got, err = o.ChangeToken(t.Context(), 8, 1, nil)
			case "bad chat":
				got, err = o.ChangeToken(t.Context(), 8, 0, func(context.Context, tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error) {
					t.Fatal("called")
					return tokencrypto.TelegramTokenRef{}, nil
				})
			}
			if err != ErrActivationConfiguration || got != (DeliveryLifecycleState{}) || s.sets != 0 || s.clears != 0 {
				t.Fatal("invalid input wrote")
			}
			if _, err = o.Pair(old.Version); err != ErrActivationStale {
				t.Fatal("invalid operation retained old pair")
			}
		})
	}
}
func TestDeliveryLifecycleDeniedNoStorageOrVault(t *testing.T) {
	s := ownerUnitSeed()
	o := ownerUnitNew(t, s, activationTestAuth(func(context.Context, DeliveryPairVersion) error { return errors.New("private auth") }), restoreUnitQueue(func() error { return nil }))
	if _, err := o.Set(t.Context(), 8, ownerUnitMetadata()); err != ErrActivationDenied {
		t.Fatal(err)
	}
	if _, err := o.ChangeToken(t.Context(), 8, 1, func(context.Context, tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error) {
		t.Fatal("vault called")
		return tokencrypto.TelegramTokenRef{}, nil
	}); err != ErrActivationDenied {
		t.Fatal(err)
	}
	if s.reads+s.sets+s.clears != 0 {
		t.Fatal("denied callback accessed store")
	}
}
func TestDeliveryLifecycleTokenRotationAndCreation(t *testing.T) {
	for _, initial := range []bool{false, true} {
		t.Run(fmt.Sprint(initial), func(t *testing.T) {
			s := ownerUnitSeed()
			expected := int64(8)
			old := settingsUnitRef(1)
			if initial {
				s = &ownerUnitStore{}
				expected = 0
				old = tokencrypto.TelegramTokenRef{}
			}
			var calls, checks int
			var marker DeliveryPairVersion
			o := ownerUnitNew(t, s, activationTestAuth(func(_ context.Context, v DeliveryPairVersion) error {
				checks++
				if marker == (DeliveryPairVersion{}) {
					marker = v
				} else if marker != v {
					t.Fatal("operation marker changed")
				}
				return nil
			}), restoreUnitQueue(func() error { return nil }))
			next := settingsUnitRef(2)
			if initial {
				next = settingsUnitRef(1)
			}
			got, err := o.ChangeToken(t.Context(), expected, 91, func(_ context.Context, prior tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error) {
				calls++
				if prior != old {
					t.Fatal("not exact prior ref")
				}
				return next, nil
			})
			if err != nil || calls != 1 || checks != 3 || got.Revision != expected+1 || !got.Configured || o.boundary.EnabledFor(got.Version) {
				t.Fatal("rotation failed", err)
			}
			pair, err := o.Pair(got.Version)
			if err != nil || pair.TokenRef != next || pair.ChatID != 91 {
				t.Fatal("wrong rotation pair")
			}
		})
	}
}
func TestDeliveryLifecycleInvalidRotationsDoNotPersist(t *testing.T) {
	for _, rev := range []int64{0, 1, 3} {
		t.Run(fmt.Sprint(rev), func(t *testing.T) {
			s := ownerUnitSeed()
			o := ownerUnitDefault(t, s)
			_, err := o.ChangeToken(t.Context(), 8, 1, func(context.Context, tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error) {
				ref := settingsUnitRef(1)
				ref.Revision = rev
				return ref, nil
			})
			if err != ErrDeliveryLifecycleMetadata || s.sets != 0 {
				t.Fatal("invalid rotation persisted", err)
			}
		})
	}
}
func TestDeliveryLifecycleResetFencesLateVault(t *testing.T) {
	s := ownerUnitSeed()
	o := ownerUnitDefault(t, s)
	old, err := o.Load(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	entered, release := make(chan struct{}), make(chan struct{})
	done := make(chan error, 1)
	go func() {
		_, err := o.ChangeToken(context.Background(), 8, 42, func(ctx context.Context, old tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error) {
			close(entered)
			<-release
			if ctx.Err() == nil {
				t.Error("Reset did not cancel")
			}
			return settingsUnitRef(2), nil
		})
		done <- err
	}()
	<-entered
	if err = o.Reset(); err != nil {
		t.Fatal(err)
	}
	if _, err = o.Load(t.Context()); err != ErrActivationBusy {
		t.Fatal("stale callback fence lost")
	}
	if _, err = o.Pair(old.Version); err != ErrActivationBusy {
		t.Fatal("pending pair accessible")
	}
	close(release)
	if err = <-done; err != ErrActivationStale {
		t.Fatal("late write revived", err)
	}
	if s.sets != 0 {
		t.Fatal("late result persisted")
	}
	if _, err = o.Pair(old.Version); err != ErrActivationStale {
		t.Fatal("old pair revived")
	}
	if _, err = o.Load(t.Context()); err != nil {
		t.Fatal("explicit later load blocked", err)
	}
}
func TestDeliveryLifecycleSuspendPrecedesVaultAndMetadata(t *testing.T) {
	s := ownerUnitSeed()
	var queueCalls int
	var o *DeliveryLifecycleOwner
	q := restoreUnitQueue(func() error {
		queueCalls++
		if queueCalls > 1 {
			if o.boundary.version != (DeliveryPairVersion{}) {
				t.Fatal("binding not revoked")
			}
			if s.sets != 0 {
				t.Fatal("write before suspend")
			}
		}
		return nil
	})
	o = ownerUnitNew(t, s, activationTestAuth(ownerUnitAllow), q)
	if _, err := o.ChangeToken(t.Context(), 8, 42, func(context.Context, tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error) {
		if queueCalls != 2 {
			t.Fatal("vault before suspend")
		}
		return settingsUnitRef(2), nil
	}); err != nil {
		t.Fatal(err)
	}
}
func TestDeliveryLifecycleCallbackErrorsSafeAndNoReplay(t *testing.T) {
	s := ownerUnitSeed()
	o := ownerUnitDefault(t, s)
	var calls int
	_, err := o.ChangeToken(t.Context(), 8, 42, func(context.Context, tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error) {
		calls++
		return settingsUnitRef(2), errors.New("PRIVATE_TOKEN")
	})
	if err != ErrDeliveryLifecycleMetadata || calls != 1 || s.sets != 0 || strings.Contains(fmt.Sprint(err), "PRIVATE_TOKEN") {
		t.Fatal("callback error replayed/disclosed")
	}
	s.set = func(context.Context, int64, DeliveryRestoreMetadata) (DeliveryMetadataSnapshot, error) {
		return DeliveryMetadataSnapshot{}, errors.New("PRIVATE_SQL")
	}
	if _, err = o.Set(t.Context(), 8, ownerUnitMetadata()); err != ErrDeliveryLifecycleMetadata || strings.Contains(fmt.Sprint(err), "PRIVATE_SQL") || s.sets != 1 {
		t.Fatal("store error replayed/disclosed")
	}
}
func TestDeliveryLifecycleCanceledStillSuspends(t *testing.T) {
	s := ownerUnitSeed()
	var calls int
	o := ownerUnitNew(t, s, activationTestAuth(ownerUnitAllow), restoreUnitQueue(func() error { calls++; return nil }))
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := o.Load(ctx); err != ErrActivationCanceled || calls != 2 || s.reads != 0 {
		t.Fatal("canceled operation skipped revocation/suspension", err)
	}
}
func TestDeliveryLifecycleNilZeroAndFormatting(t *testing.T) {
	var nilOwner *DeliveryLifecycleOwner
	for _, o := range []*DeliveryLifecycleOwner{nilOwner, {}} {
		if _, err := o.Load(t.Context()); err != ErrActivationConfiguration {
			t.Fatal("zero accepted")
		}
		if err := o.Reset(); err != ErrActivationConfiguration {
			t.Fatal("zero Reset accepted")
		}
		if _, err := o.Pair(DeliveryPairVersion{1}); err != ErrActivationConfiguration {
			t.Fatal("zero Pair accepted")
		}
	}
	o := ownerUnitDefault(t, ownerUnitSeed())
	state, err := o.Load(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	for _, v := range []any{o, state} {
		for _, verb := range []string{"%v", "%+v", "%#v", "%s"} {
			s := fmt.Sprintf(verb, v)
			if !strings.Contains(s, "redacted") || strings.Contains(s, "270001") {
				t.Fatal("format disclosed")
			}
		}
	}
}
