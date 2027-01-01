package backup

import (
	"context"
	"errors"
	"fmt"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/auth"
	tokencrypto "github.com/1mishots/mimas/panel/internal/crypto"
)

// Independently derived lifecycle fixtures carry public synthetic metadata only.
// They do not construct transports, workers, archives, or live vault credentials.
type ownerIndependentStore struct {
	mu                         sync.Mutex
	value                      DeliveryMetadataSnapshot
	readHook                   func(context.Context) error
	setHook                    func(context.Context, int64, DeliveryRestoreMetadata) error
	clearHook                  func(context.Context, int64) error
	loaderHook                 func(context.Context) error
	sets, clears, reads, loads int
}

func ownerIndependentMetadata(rev int64) DeliveryRestoreMetadata {
	return DeliveryRestoreMetadata{ChatID: 270001, TokenRef: tokencrypto.TelegramTokenRef{ID: "00000000-0000-4000-8000-000000000027", Revision: rev}}
}
func ownerIndependentConfigured() *ownerIndependentStore {
	return &ownerIndependentStore{value: DeliveryMetadataSnapshot{Revision: 7, Configured: true, TokenCurrent: true, Metadata: ownerIndependentMetadata(3)}}
}
func (s *ownerIndependentStore) snapshot() DeliveryMetadataSnapshot {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.value
}
func (s *ownerIndependentStore) Read(ctx context.Context) (DeliveryMetadataSnapshot, error) {
	s.mu.Lock()
	s.reads++
	hook := s.readHook
	s.mu.Unlock()
	if hook != nil {
		if err := hook(ctx); err != nil {
			return DeliveryMetadataSnapshot{}, err
		}
	}
	if err := ctx.Err(); err != nil {
		return DeliveryMetadataSnapshot{}, err
	}
	return s.snapshot(), nil
}
func (s *ownerIndependentStore) Set(ctx context.Context, expected int64, md DeliveryRestoreMetadata) (DeliveryMetadataSnapshot, error) {
	s.mu.Lock()
	s.sets++
	hook := s.setHook
	s.mu.Unlock()
	if hook != nil {
		if err := hook(ctx, expected, md); err != nil {
			return DeliveryMetadataSnapshot{}, err
		}
	}
	if err := ctx.Err(); err != nil {
		return DeliveryMetadataSnapshot{}, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.value.Revision != expected {
		return DeliveryMetadataSnapshot{}, ErrDeliveryMetadataConflict
	}
	s.value = DeliveryMetadataSnapshot{Revision: expected + 1, Configured: true, TokenCurrent: true, Metadata: md}
	return s.value, nil
}
func (s *ownerIndependentStore) Clear(ctx context.Context, expected int64) (DeliveryMetadataSnapshot, error) {
	s.mu.Lock()
	s.clears++
	hook := s.clearHook
	s.mu.Unlock()
	if hook != nil {
		if err := hook(ctx, expected); err != nil {
			return DeliveryMetadataSnapshot{}, err
		}
	}
	if err := ctx.Err(); err != nil {
		return DeliveryMetadataSnapshot{}, err
	}
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.value.Revision != expected {
		return DeliveryMetadataSnapshot{}, ErrDeliveryMetadataConflict
	}
	s.value = DeliveryMetadataSnapshot{Revision: expected + 1}
	return s.value, nil
}
func (s *ownerIndependentStore) Loader(ctx context.Context) (DeliveryRestoreMetadata, error) {
	s.mu.Lock()
	s.loads++
	hook := s.loaderHook
	s.mu.Unlock()
	if hook != nil {
		if err := hook(ctx); err != nil {
			return DeliveryRestoreMetadata{}, err
		}
	}
	if err := ctx.Err(); err != nil {
		return DeliveryRestoreMetadata{}, err
	}
	v := s.snapshot()
	if !v.Configured || !v.TokenCurrent {
		return DeliveryRestoreMetadata{}, ErrDeliveryMetadataUnavailable
	}
	return v.Metadata, nil
}

type ownerIndependentQueue struct {
	mu    sync.Mutex
	calls int
	hook  func(int) error
}

func (q *ownerIndependentQueue) Disable() error {
	q.mu.Lock()
	q.calls++
	n, h := q.calls, q.hook
	q.mu.Unlock()
	if h != nil {
		return h(n)
	}
	return nil
}
func (q *ownerIndependentQueue) set(h func(int) error) { q.mu.Lock(); defer q.mu.Unlock(); q.hook = h }
func (q *ownerIndependentQueue) count() int            { q.mu.Lock(); defer q.mu.Unlock(); return q.calls }

type ownerIndependentAuth func(context.Context, DeliveryPairVersion) error

func (f ownerIndependentAuth) AuthorizeDeliveryActivation(ctx context.Context, v DeliveryPairVersion) error {
	return f(ctx, v)
}

type ownerIndependentProbe func(context.Context, DeliverySettingsPair) error

func (f ownerIndependentProbe) ProbeDeliverySettings(ctx context.Context, p DeliverySettingsPair) error {
	return f(ctx, p)
}
func ownerIndependentWait[T any](t *testing.T, ch <-chan T) T {
	t.Helper()
	select {
	case v := <-ch:
		return v
	case <-time.After(5 * time.Second):
		t.Fatal("lifecycle fixture timed out")
		var zero T
		return zero
	}
}

type ownerIndependentPrincipal func(context.Context) (auth.Principal, error)

func (f ownerIndependentPrincipal) ResolveDeliveryPrincipal(ctx context.Context) (auth.Principal, error) {
	return f(ctx)
}

type ownerIndependentConfirmation func(context.Context, auth.Principal) (bool, error)

func (f ownerIndependentConfirmation) Confirmed(ctx context.Context, p auth.Principal) (bool, error) {
	return f(ctx, p)
}
func ownerIndependentNew(t *testing.T, s *ownerIndependentStore, q *ownerIndependentQueue, a DeliveryAdminAuthorizer) *DeliveryLifecycleOwner {
	t.Helper()
	if a == nil {
		a = ownerIndependentAuth(func(context.Context, DeliveryPairVersion) error { return nil })
	}
	o, err := NewDeliveryLifecycleOwner(a, ownerIndependentProbe(func(context.Context, DeliverySettingsPair) error {
		t.Error("lifecycle mutation unexpectedly probed")
		return nil
	}), q, s)
	if err != nil {
		t.Fatal(err)
	}
	return o
}
func ownerIndependentLoad(t *testing.T, o *DeliveryLifecycleOwner) DeliveryLifecycleState {
	t.Helper()
	state, err := o.Load(t.Context())
	if err != nil || !state.Configured || state.Version == (DeliveryPairVersion{}) {
		t.Fatal("configured state not loaded", err)
	}
	return state
}
func ownerIndependentUnbound(t *testing.T, o *DeliveryLifecycleOwner, old DeliveryPairVersion) {
	t.Helper()
	if _, err := o.Pair(old); err == nil {
		t.Error("old lifecycle pair remains bound")
	}
}
func ownerIndependentSafeError(t *testing.T, err error) {
	t.Helper()
	if err == nil {
		t.Fatal("expected failure")
	}
	if strings.Contains(fmt.Sprintf("%v %+v %#v", err, err, err), "SYNTHETIC_PRIVATE_DETAIL") || errors.Unwrap(err) != nil {
		t.Fatal("raw callback detail escaped")
	}
}

func TestDeliveryOwnerIndependentSetWaitsForSuspensionAndRevokesOldPair(t *testing.T) {
	s, q := ownerIndependentConfigured(), &ownerIndependentQueue{}
	o := ownerIndependentNew(t, s, q, nil)
	old := ownerIndependentLoad(t, o)
	entered, release := make(chan struct{}), make(chan struct{})
	defer func() {
		select {
		case <-release:
		default:
			close(release)
		}
	}()
	q.set(func(int) error { close(entered); <-release; return nil })
	var calls atomic.Int64
	s.setHook = func(_ context.Context, rev int64, md DeliveryRestoreMetadata) error {
		calls.Add(1)
		if rev != 7 || md != ownerIndependentMetadata(3) {
			t.Error("wrong whole tuple/CAS")
		}
		ownerIndependentUnbound(t, o, old.Version)
		return nil
	}
	done := make(chan error, 1)
	go func() { _, err := o.Set(t.Context(), 7, ownerIndependentMetadata(3)); done <- err }()
	ownerIndependentWait(t, entered)
	ownerIndependentUnbound(t, o, old.Version)
	if calls.Load() != 0 {
		t.Fatal("Set called before queue suspension completed")
	}
	close(release)
	if err := ownerIndependentWait(t, done); err != nil {
		t.Fatal(err)
	}
	if calls.Load() != 1 || s.snapshot().Revision != 8 {
		t.Fatal("Set was retried or lost")
	}
}

func TestDeliveryOwnerIndependentFailedSuspensionNeverTouchesStorage(t *testing.T) {
	for _, operation := range []string{"set", "clear", "token", "load"} {
		t.Run(operation, func(t *testing.T) {
			s, q := ownerIndependentConfigured(), &ownerIndependentQueue{}
			o := ownerIndependentNew(t, s, q, nil)
			old := ownerIndependentLoad(t, o)
			s.mu.Lock()
			readsBefore := s.reads
			s.mu.Unlock()
			q.set(func(int) error { return errors.New("SYNTHETIC_PRIVATE_DETAIL queue") })
			var state DeliveryLifecycleState
			var err error
			called := false
			switch operation {
			case "set":
				state, err = o.Set(t.Context(), 7, ownerIndependentMetadata(3))
			case "clear":
				state, err = o.Clear(t.Context(), 7)
			case "token":
				state, err = o.ChangeToken(t.Context(), 7, 270002, func(context.Context, tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error) {
					called = true
					return ownerIndependentMetadata(4).TokenRef, nil
				})
			case "load":
				state, err = o.Load(t.Context())
			}
			ownerIndependentSafeError(t, err)
			if state.Version != (DeliveryPairVersion{}) || called {
				t.Fatal("failed suspension reached write/publication")
			}
			ownerIndependentUnbound(t, o, old.Version)
			s.mu.Lock()
			defer s.mu.Unlock()
			if s.reads != readsBefore || s.sets != 0 || s.clears != 0 {
				t.Fatal("storage callback ran after failed suspension")
			}
		})
	}
}

func TestDeliveryOwnerIndependentAmbiguousMetadataCommitDoesNotRetryOrRebind(t *testing.T) {
	for _, operation := range []string{"set", "clear"} {
		t.Run(operation, func(t *testing.T) {
			s, q := ownerIndependentConfigured(), &ownerIndependentQueue{}
			o := ownerIndependentNew(t, s, q, nil)
			old := ownerIndependentLoad(t, o)
			raw := errors.New("SYNTHETIC_PRIVATE_DETAIL ambiguous commit")
			if operation == "set" {
				s.setHook = func(_ context.Context, rev int64, md DeliveryRestoreMetadata) error {
					s.mu.Lock()
					s.value = DeliveryMetadataSnapshot{Revision: rev + 1, Configured: true, TokenCurrent: true, Metadata: md}
					s.mu.Unlock()
					return raw
				}
			} else {
				s.clearHook = func(_ context.Context, rev int64) error {
					s.mu.Lock()
					s.value = DeliveryMetadataSnapshot{Revision: rev + 1}
					s.mu.Unlock()
					return raw
				}
			}
			var state DeliveryLifecycleState
			var err error
			if operation == "set" {
				state, err = o.Set(t.Context(), 7, ownerIndependentMetadata(3))
			} else {
				state, err = o.Clear(t.Context(), 7)
			}
			ownerIndependentSafeError(t, err)
			if state.Version != (DeliveryPairVersion{}) {
				t.Fatal("ambiguous write exposed version")
			}
			ownerIndependentUnbound(t, o, old.Version)
			s.mu.Lock()
			sets, clears := s.sets, s.clears
			s.mu.Unlock()
			if sets+clears != 1 {
				t.Fatal("ambiguous write automatically repeated")
			}
			// Only an explicit later Load may observe committed state, always with a new disabled marker.
			got, err := o.Load(t.Context())
			if err != nil || got.Revision != 8 {
				t.Fatal("explicit reconciliation failed", err)
			}
			if operation == "set" {
				if !got.Configured || got.Version == old.Version || got.Version == (DeliveryPairVersion{}) {
					t.Fatal("reconciled metadata reused old marker")
				}
			} else if got.Configured || got.Version != (DeliveryPairVersion{}) {
				t.Fatal("cleared metadata restored binding")
			}
		})
	}
}

func TestDeliveryOwnerIndependentAmbiguousVaultWriteLeavesMetadataUntouched(t *testing.T) {
	s, q := ownerIndependentConfigured(), &ownerIndependentQueue{}
	o := ownerIndependentNew(t, s, q, nil)
	old := ownerIndependentLoad(t, o)
	var calls int
	state, err := o.ChangeToken(t.Context(), 7, 270002, func(_ context.Context, ref tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error) {
		calls++
		if ref != ownerIndependentMetadata(3).TokenRef {
			t.Fatal("wrong prior vault ref")
		}
		s.mu.Lock()
		s.value.TokenCurrent = false
		s.mu.Unlock()
		return ownerIndependentMetadata(4).TokenRef, errors.New("SYNTHETIC_PRIVATE_DETAIL vault commit unknown")
	})
	ownerIndependentSafeError(t, err)
	if state.Version != (DeliveryPairVersion{}) || calls != 1 {
		t.Fatal("uncertain vault result was published or replayed")
	}
	ownerIndependentUnbound(t, o, old.Version)
	if s.snapshot().Revision != 7 || s.snapshot().Metadata != ownerIndependentMetadata(3) {
		t.Fatal("vault uncertainty rewrote metadata")
	}
	if _, err = o.Load(t.Context()); err == nil {
		t.Fatal("stale exact ref loaded after unknown vault result")
	}
	s.mu.Lock()
	sets := s.sets
	s.mu.Unlock()
	if sets != 0 {
		t.Fatal("metadata write ran after failed vault update")
	}
}

func TestDeliveryOwnerIndependentResetCancelsWriterButKeepsFenceUntilExit(t *testing.T) {
	s, q := ownerIndependentConfigured(), &ownerIndependentQueue{}
	o := ownerIndependentNew(t, s, q, nil)
	old := ownerIndependentLoad(t, o)
	entered, release, canceled := make(chan struct{}), make(chan struct{}), make(chan struct{})
	defer func() {
		select {
		case <-release:
		default:
			close(release)
		}
	}()
	done := make(chan error, 1)
	go func() {
		_, err := o.ChangeToken(t.Context(), 7, 270002, func(ctx context.Context, _ tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error) {
			close(entered)
			go func() { <-ctx.Done(); close(canceled) }()
			<-release
			return ownerIndependentMetadata(4).TokenRef, nil
		})
		done <- err
	}()
	ownerIndependentWait(t, entered)
	if err := o.Reset(); err != nil {
		t.Fatal(err)
	}
	ownerIndependentWait(t, canceled)
	ownerIndependentUnbound(t, o, old.Version)
	if _, err := o.Load(t.Context()); err == nil {
		t.Error("Load crossed still-running writer fence")
	}
	if _, err := o.Set(t.Context(), 7, ownerIndependentMetadata(3)); err == nil {
		t.Error("Set crossed still-running writer fence")
	}
	close(release)
	if err := ownerIndependentWait(t, done); err == nil {
		t.Fatal("late writer published after Reset")
	}
	if s.snapshot().Revision != 7 {
		t.Fatal("late writer mutated metadata after Reset")
	}
	ownerIndependentUnbound(t, o, old.Version)
	got := ownerIndependentLoad(t, o)
	if got.Version == old.Version {
		t.Fatal("explicit reload reused revoked marker")
	}
}

func TestDeliveryOwnerIndependentStaleCASCannotRotateVault(t *testing.T) {
	s, q := ownerIndependentConfigured(), &ownerIndependentQueue{}
	o := ownerIndependentNew(t, s, q, nil)
	old := ownerIndependentLoad(t, o)
	var calls int
	state, err := o.ChangeToken(t.Context(), 6, 270002, func(context.Context, tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error) {
		calls++
		return ownerIndependentMetadata(4).TokenRef, nil
	})
	if err == nil || state.Version != (DeliveryPairVersion{}) || calls != 0 {
		t.Fatal("stale metadata revision rotated vault")
	}
	ownerIndependentUnbound(t, o, old.Version)
	if s.snapshot().Revision != 7 {
		t.Fatal("stale CAS wrote metadata")
	}
}

func TestDeliveryOwnerIndependentConfirmedAdminStillRequiredForMutation(t *testing.T) {
	admin := auth.Principal{Kind: auth.KindSession, Stage: auth.StageFull, Role: auth.RoleAdministrator, AdminID: "synthetic-admin", CredentialID: "synthetic-session"}
	operator, api, incomplete := admin, admin, admin
	operator.Role = auth.RoleOperator
	api.Kind = auth.KindAPI
	incomplete.Stage = auth.StageSecondFactor
	for _, tc := range []struct {
		name      string
		p         auth.Principal
		confirmed bool
	}{{"operator", operator, true}, {"api token", api, true}, {"incomplete session", incomplete, true}, {"unconfirmed admin", admin, false}} {
		t.Run(tc.name, func(t *testing.T) {
			a, err := NewConfirmedDeliveryAdmin(ownerIndependentPrincipal(func(context.Context) (auth.Principal, error) { return tc.p, nil }), ownerIndependentConfirmation(func(context.Context, auth.Principal) (bool, error) { return tc.confirmed, nil }))
			if err != nil {
				t.Fatal(err)
			}
			s, q := ownerIndependentConfigured(), &ownerIndependentQueue{}
			o := ownerIndependentNew(t, s, q, a)
			for _, op := range []string{"set", "clear", "token"} {
				calls := 0
				var state DeliveryLifecycleState
				switch op {
				case "set":
					state, err = o.Set(t.Context(), 7, ownerIndependentMetadata(3))
				case "clear":
					state, err = o.Clear(t.Context(), 7)
				case "token":
					state, err = o.ChangeToken(t.Context(), 7, 270002, func(context.Context, tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error) {
						calls++
						return ownerIndependentMetadata(4).TokenRef, nil
					})
				}
				if !errors.Is(err, ErrActivationDenied) || state.Version != (DeliveryPairVersion{}) || calls != 0 {
					t.Errorf("%s bypassed confirmed full-session Administrator: %v", op, err)
				}
			}
			s.mu.Lock()
			defer s.mu.Unlock()
			if s.sets != 0 || s.clears != 0 {
				t.Fatal("unauthorized store mutation")
			}
		})
	}
}

func TestDeliveryOwnerIndependentPostWriteRoleDowngradeCannotPublish(t *testing.T) {
	for _, operation := range []string{"set", "clear", "token"} {
		t.Run(operation, func(t *testing.T) {
			var downgraded atomic.Bool
			var authCalls atomic.Int64
			key := struct{ tag string }{"request"}
			ctx := context.WithValue(t.Context(), key, "same-session")
			a, err := NewConfirmedDeliveryAdmin(ownerIndependentPrincipal(func(c context.Context) (auth.Principal, error) {
				if c.Value(key) != "same-session" {
					t.Error("operation lost authenticated request context")
				}
				authCalls.Add(1)
				p := auth.Principal{Kind: auth.KindSession, Stage: auth.StageFull, Role: auth.RoleAdministrator, AdminID: "synthetic-admin", CredentialID: "synthetic-session"}
				if downgraded.Load() {
					p.Role = auth.RoleReadOnly
				}
				return p, nil
			}), ownerIndependentConfirmation(func(context.Context, auth.Principal) (bool, error) { return true, nil }))
			if err != nil {
				t.Fatal(err)
			}
			s, q := ownerIndependentConfigured(), &ownerIndependentQueue{}
			o := ownerIndependentNew(t, s, q, a)
			old := ownerIndependentLoad(t, o)
			var state DeliveryLifecycleState
			switch operation {
			case "set":
				s.setHook = func(context.Context, int64, DeliveryRestoreMetadata) error { downgraded.Store(true); return nil }
				state, err = o.Set(ctx, 7, ownerIndependentMetadata(3))
			case "clear":
				s.clearHook = func(context.Context, int64) error { downgraded.Store(true); return nil }
				state, err = o.Clear(ctx, 7)
			case "token":
				state, err = o.ChangeToken(ctx, 7, 270002, func(context.Context, tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error) {
					downgraded.Store(true)
					return ownerIndependentMetadata(4).TokenRef, nil
				})
			}
			if !errors.Is(err, ErrActivationDenied) || state.Version != (DeliveryPairVersion{}) || authCalls.Load() < 2 {
				t.Fatal("authorization loss after write published settings", err, authCalls.Load())
			}
			ownerIndependentUnbound(t, o, old.Version)
		})
	}
}

func TestDeliveryOwnerIndependentFreshLoadStaleAndEmptyAreNotReplacementBindings(t *testing.T) {
	for _, configured := range []bool{false, true} {
		t.Run(fmt.Sprint("configured_", configured), func(t *testing.T) {
			s, q := ownerIndependentConfigured(), &ownerIndependentQueue{}
			o := ownerIndependentNew(t, s, q, nil)
			old := ownerIndependentLoad(t, o)
			s.mu.Lock()
			s.value = DeliveryMetadataSnapshot{Revision: 8, Configured: configured, TokenCurrent: false, Metadata: ownerIndependentMetadata(4)}
			if !configured {
				s.value.Metadata = DeliveryRestoreMetadata{}
			}
			s.mu.Unlock()
			state, err := o.Load(t.Context())
			if configured {
				if err == nil || state.Version != (DeliveryPairVersion{}) {
					t.Fatal("stale ref silently replaced")
				}
			} else if err != nil || state.Configured || state.Revision != 8 || state.Version != (DeliveryPairVersion{}) {
				t.Fatal("empty snapshot rebound pair", err)
			}
			ownerIndependentUnbound(t, o, old.Version)
		})
	}
}

func TestDeliveryOwnerIndependentSuccessfulTokenChangePublishesExactDisabledBinding(t *testing.T) {
	s, q := ownerIndependentConfigured(), &ownerIndependentQueue{}
	var authCalls int
	var markers []DeliveryPairVersion
	var authContexts []context.Context
	o := ownerIndependentNew(t, s, q, ownerIndependentAuth(func(ctx context.Context, marker DeliveryPairVersion) error {
		authCalls++
		markers = append(markers, marker)
		authContexts = append(authContexts, ctx)
		return nil
	}))
	old := ownerIndependentLoad(t, o)
	var calls int
	nextMD := ownerIndependentMetadata(4)
	nextMD.ChatID = 270002
	state, err := o.ChangeToken(t.Context(), 7, nextMD.ChatID, func(_ context.Context, prior tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error) {
		calls++
		ownerIndependentUnbound(t, o, old.Version)
		if prior != ownerIndependentMetadata(3).TokenRef {
			t.Error("vault writer received substituted prior ref")
		}
		if q.count() < 3 {
			t.Error("vault writer called before queue suspended")
		}
		return nextMD.TokenRef, nil
	})
	if err != nil || state.Revision != 8 || !state.Configured || state.Version == (DeliveryPairVersion{}) || state.Version == old.Version || calls != 1 || authCalls < 2 {
		t.Fatal("wrong token mutation outcome", err)
	}
	if len(markers) != 3 {
		t.Fatal("expected three token-change authorization checks")
	}
	for i, marker := range markers {
		if marker == (DeliveryPairVersion{}) || marker != markers[0] || authContexts[i] != authContexts[0] {
			t.Fatal("authorization did not preserve operation nonce/context")
		}
	}
	pair, err := o.Pair(state.Version)
	if err != nil || pair.ChatID != nextMD.ChatID || pair.TokenRef != nextMD.TokenRef || pair.Version != state.Version {
		t.Fatal("new pair was mixed", err)
	}
	ownerIndependentUnbound(t, o, old.Version)
	// The public surface deliberately cannot activate, run or enqueue work.
	for _, name := range []string{"Enable", "Activate", "RunDue", "Enqueue", "Deliver"} {
		if _, ok := reflect.TypeOf(o).MethodByName(name); ok {
			t.Errorf("lifecycle owner exposes dispatch/activation method %s", name)
		}
	}
}

func TestDeliveryOwnerIndependentReadbackMismatchNeverPublishesRequestedPair(t *testing.T) {
	s, q := ownerIndependentConfigured(), &ownerIndependentQueue{}
	o := ownerIndependentNew(t, s, q, nil)
	old := ownerIndependentLoad(t, o)
	var reads atomic.Int64
	// Read 1 supplies the expected old state; read 2 simulates a distinct committed snapshot.
	s.readHook = func(context.Context) error {
		if reads.Add(1) == 2 {
			s.mu.Lock()
			s.value.Metadata.ChatID = 270099
			s.mu.Unlock()
		}
		return nil
	}
	state, err := o.Set(t.Context(), 7, ownerIndependentMetadata(3))
	if err == nil || state.Version != (DeliveryPairVersion{}) {
		t.Fatal("mismatched readback published requested pair")
	}
	ownerIndependentUnbound(t, o, old.Version)
}

func TestDeliveryOwnerIndependentExistingPermitRevokedBeforeSuspendWait(t *testing.T) {
	s, q := ownerIndependentConfigured(), &ownerIndependentQueue{}
	o, err := NewDeliveryLifecycleOwner(ownerIndependentAuth(func(context.Context, DeliveryPairVersion) error { return nil }), ownerIndependentProbe(func(context.Context, DeliverySettingsPair) error { return nil }), q, s)
	if err != nil {
		t.Fatal(err)
	}
	old := ownerIndependentLoad(t, o)
	// Test-only access to the private boundary models a previously authorized
	// owner. No activation API is added to the new public owner surface.
	if err = o.boundary.Enable(t.Context(), old.Version); err != nil || !o.boundary.EnabledFor(old.Version) {
		t.Fatal("fixture did not establish old permit", err)
	}
	entered, release := make(chan struct{}), make(chan struct{})
	defer func() {
		select {
		case <-release:
		default:
			close(release)
		}
	}()
	q.set(func(int) error {
		if o.boundary.EnabledFor(old.Version) {
			t.Error("queue Disable began before old activation revoked")
		}
		close(entered)
		<-release
		return nil
	})
	done := make(chan DeliveryLifecycleState, 1)
	go func() {
		state, err := o.Set(t.Context(), 7, ownerIndependentMetadata(3))
		if err != nil {
			t.Error(err)
		}
		done <- state
	}()
	ownerIndependentWait(t, entered)
	if o.boundary.EnabledFor(old.Version) {
		t.Fatal("old permit survived waiting Disable")
	}
	close(release)
	next := ownerIndependentWait(t, done)
	if next.Version == old.Version || o.boundary.EnabledFor(next.Version) || o.boundary.EnabledFor(old.Version) {
		t.Fatal("new binding inherited permission")
	}
}

func TestDeliveryOwnerIndependentResetAfterCommitNeverPublishesLateReadback(t *testing.T) {
	for _, phase := range []string{"postwrite authorization", "readback"} {
		t.Run(phase, func(t *testing.T) {
			s, q := ownerIndependentConfigured(), &ownerIndependentQueue{}
			entered, release := make(chan struct{}), make(chan struct{})
			defer func() {
				select {
				case <-release:
				default:
					close(release)
				}
			}()
			var auths, reads atomic.Int64
			a := ownerIndependentAuth(func(context.Context, DeliveryPairVersion) error {
				if auths.Add(1) == 2 && phase == "postwrite authorization" {
					close(entered)
					<-release
				}
				return nil
			})
			o := ownerIndependentNew(t, s, q, a)
			old := ownerIndependentLoad(t, o)
			s.readHook = func(context.Context) error {
				if reads.Add(1) == 2 && phase == "readback" {
					close(entered)
					<-release
				}
				return nil
			}
			done := make(chan error, 1)
			go func() { _, err := o.Set(t.Context(), 7, ownerIndependentMetadata(3)); done <- err }()
			ownerIndependentWait(t, entered)
			if s.snapshot().Revision != 8 {
				t.Fatal("fixture did not reach committed write")
			}
			if err := o.Reset(); err != nil {
				t.Fatal(err)
			}
			ownerIndependentUnbound(t, o, old.Version)
			if _, err := o.Load(t.Context()); err == nil {
				t.Error("reconciliation crossed unfinished committed callback")
			}
			close(release)
			if err := ownerIndependentWait(t, done); err == nil {
				t.Fatal("Reset lost to late postcommit callback")
			}
			got := ownerIndependentLoad(t, o)
			if got.Revision != 8 || got.Version == old.Version {
				t.Fatal("explicit postcommit reconciliation lost durable state")
			}
		})
	}
}
