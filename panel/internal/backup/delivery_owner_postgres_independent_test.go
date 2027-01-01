package backup

import (
	"context"
	"errors"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/auth"
	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/schema"
	"github.com/jackc/pgx/v5/pgxpool"
)

// Independent integration fixtures use real application-role SQL, Ring and
// vault. All keys and token strings are disposable synthetic values. The queue,
// principal and confirmation are inert doubles; no sender or archive exists.
type ownerPGIndependentFixture struct {
	store  *DeliveryMetadataStore
	vault  *panelcrypto.TelegramTokenStore
	app    *pgxpool.Pool
	auth   *ConfirmedDeliveryAdmin
	probes atomic.Int64
}

type ownerPGIndependentPrincipal struct{}

func (ownerPGIndependentPrincipal) ResolveDeliveryPrincipal(context.Context) (auth.Principal, error) {
	return auth.Principal{Kind: auth.KindSession, Stage: auth.StageFull, Role: auth.RoleAdministrator, AdminID: "synthetic-db-admin", CredentialID: "synthetic-db-session"}, nil
}

type ownerPGIndependentConfirmation struct{}

func (ownerPGIndependentConfirmation) Confirmed(context.Context, auth.Principal) (bool, error) {
	return true, nil
}

type ownerPGIndependentProbe struct{ n *atomic.Int64 }

func (p ownerPGIndependentProbe) ProbeDeliverySettings(context.Context, DeliverySettingsPair) error {
	p.n.Add(1)
	return errors.New("synthetic probe must not be used by a disabled owner")
}

type ownerPGIndependentQueue struct{ calls atomic.Int64 }

func (q *ownerPGIndependentQueue) Disable() error { q.calls.Add(1); return nil }

func ownerPGIndependentNewFixture(t *testing.T) *ownerPGIndependentFixture {
	t.Helper()
	d := dbtest.Fresh(t)
	if _, err := schema.Migrate(t.Context(), d.OwnerURL); err != nil {
		t.Fatal(err)
	}
	app, err := db.Open(t.Context(), d.AppURL)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(app.Close)
	path := filepath.Join(t.TempDir(), "synthetic-owner-db-kek")
	if err := panelcrypto.InitKeyFile(path); err != nil {
		t.Fatal(err)
	}
	key, err := panelcrypto.LoadKeyFile(path)
	if err != nil {
		t.Fatal(err)
	}
	ring, err := panelcrypto.Open(t.Context(), app, key)
	if err != nil {
		t.Fatal(err)
	}
	vault, err := panelcrypto.NewTelegramTokenStore(app, ring)
	if err != nil {
		t.Fatal(err)
	}
	store, err := NewDeliveryMetadataStore(app)
	if err != nil {
		t.Fatal(err)
	}
	a, err := NewConfirmedDeliveryAdmin(ownerPGIndependentPrincipal{}, ownerPGIndependentConfirmation{})
	if err != nil {
		t.Fatal(err)
	}
	return &ownerPGIndependentFixture{store: store, vault: vault, app: app, auth: a}
}
func (f *ownerPGIndependentFixture) owner(t *testing.T, store DeliveryLifecycleMetadataStore) *DeliveryLifecycleOwner {
	t.Helper()
	o, err := NewDeliveryLifecycleOwner(f.auth, ownerPGIndependentProbe{&f.probes}, &ownerPGIndependentQueue{}, store)
	if err != nil {
		t.Fatal(err)
	}
	return o
}
func (f *ownerPGIndependentFixture) seeded(t *testing.T) (DeliveryRestoreMetadata, DeliveryLifecycleState) {
	t.Helper()
	ref, err := f.vault.Create(t.Context(), []byte("2800:synthetic_OWNER_DB_INDEPENDENT"))
	if err != nil {
		t.Fatal(err)
	}
	md := DeliveryRestoreMetadata{ChatID: 2800001, TokenRef: ref}
	o := f.owner(t, f.store)
	state, err := o.Set(t.Context(), 0, md)
	if err != nil || state.Revision != 1 || !state.Configured {
		t.Fatal("seed failed", err)
	}
	f.disabled(t, o, state, md)
	return md, state
}
func (f *ownerPGIndependentFixture) disabled(t *testing.T, o *DeliveryLifecycleOwner, state DeliveryLifecycleState, want DeliveryRestoreMetadata) {
	t.Helper()
	pair, err := o.Pair(state.Version)
	if err != nil || state.Version == (DeliveryPairVersion{}) || pair.ChatID != want.ChatID || pair.TokenRef != want.TokenRef || o.boundary.EnabledFor(state.Version) || f.probes.Load() != 0 {
		t.Fatal("disabled exact pair not observed", err)
	}
}
func ownerPGIndependentWait[T any](t *testing.T, ch <-chan T) T {
	t.Helper()
	select {
	case v := <-ch:
		return v
	case <-time.After(15 * time.Second):
		t.Fatal("synthetic rendezvous timed out")
	}
	var zero T
	return zero
}

type ownerPGIndependentHookStore struct {
	base *DeliveryMetadataStore
	set  func(context.Context, int64, DeliveryRestoreMetadata) (DeliveryMetadataSnapshot, error)
}

func (s *ownerPGIndependentHookStore) Read(ctx context.Context) (DeliveryMetadataSnapshot, error) {
	return s.base.Read(ctx)
}
func (s *ownerPGIndependentHookStore) Set(ctx context.Context, r int64, m DeliveryRestoreMetadata) (DeliveryMetadataSnapshot, error) {
	return s.set(ctx, r, m)
}
func (s *ownerPGIndependentHookStore) Clear(ctx context.Context, r int64) (DeliveryMetadataSnapshot, error) {
	return s.base.Clear(ctx, r)
}

func TestDeliveryOwnerPostgresIndependentResetAfterCommittedCASRetainsFence(t *testing.T) {
	f := ownerPGIndependentNewFixture(t)
	old, _ := f.seeded(t)
	entered, release := make(chan struct{}), make(chan struct{})
	var once sync.Once
	unblock := func() { once.Do(func() { close(release) }) }
	defer unblock()
	var writes atomic.Int64
	wrapped := &ownerPGIndependentHookStore{base: f.store}
	wrapped.set = func(ctx context.Context, rev int64, md DeliveryRestoreMetadata) (DeliveryMetadataSnapshot, error) {
		writes.Add(1)
		saved, err := f.store.Set(ctx, rev, md)
		if err != nil {
			return saved, err
		}
		close(entered)
		<-release // Model a delayed successful response after a real commit.
		return saved, nil
	}
	o := f.owner(t, wrapped)
	loaded, err := o.Load(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	next := old
	next.ChatID++
	done := make(chan error, 1)
	go func() { _, err := o.Set(t.Context(), 1, next); done <- err }()
	ownerPGIndependentWait(t, entered)
	persisted, err := f.store.Read(t.Context())
	if err != nil || persisted.Revision != 2 || persisted.Metadata != next {
		t.Fatal("actual CAS was not committed before response pause", err)
	}
	if err := o.Reset(); err != nil {
		t.Fatal(err)
	}
	if _, err := o.Load(t.Context()); !errors.Is(err, ErrActivationBusy) {
		t.Fatal("late response fence bypassed", err)
	}
	unblock()
	if err := ownerPGIndependentWait(t, done); !errors.Is(err, ErrActivationStale) {
		t.Fatal("late committed response accepted", err)
	}
	if _, err := o.Pair(loaded.Version); !errors.Is(err, ErrActivationStale) {
		t.Fatal("old marker retained", err)
	}
	if writes.Load() != 1 {
		t.Fatal("uncertain operation retried")
	}
	// Reopen a SQL store and owner against the same committed data, not an archive.
	reopened, err := NewDeliveryMetadataStore(f.app)
	if err != nil {
		t.Fatal(err)
	}
	restarted := f.owner(t, reopened)
	state, err := restarted.Load(t.Context())
	if err != nil || state.Revision != 2 || state.Version == loaded.Version {
		t.Fatal("explicit restart load failed", err)
	}
	f.disabled(t, restarted, state, next)
}

func TestDeliveryOwnerPostgresIndependentReadbackRejectsConcurrentReplacement(t *testing.T) {
	f := ownerPGIndependentNewFixture(t)
	old, _ := f.seeded(t)
	wanted, external := old, old
	wanted.ChatID++
	external.ChatID += 2
	wrapped := &ownerPGIndependentHookStore{base: f.store}
	wrapped.set = func(ctx context.Context, rev int64, md DeliveryRestoreMetadata) (DeliveryMetadataSnapshot, error) {
		saved, err := f.store.Set(ctx, rev, md)
		if err != nil {
			return saved, err
		}
		// Fault injection outside the exclusive-owner contract, not a supported
		// multi-writer deployment: an independent CAS wins before readback.
		if _, err = f.store.Set(ctx, saved.Revision, external); err != nil {
			return DeliveryMetadataSnapshot{}, err
		}
		return saved, nil
	}
	o := f.owner(t, wrapped)
	prior, err := o.Load(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	state, err := o.Set(t.Context(), 1, wanted)
	if !errors.Is(err, ErrDeliveryLifecycleMetadata) || state != (DeliveryLifecycleState{}) {
		t.Fatal("replacement silently published", err)
	}
	if _, err := o.Pair(prior.Version); !errors.Is(err, ErrActivationStale) {
		t.Fatal("failed readback retained old marker", err)
	}
	persisted, err := f.store.Read(t.Context())
	if err != nil || persisted.Revision != 3 || persisted.Metadata != external {
		t.Fatal("external exact CAS not preserved", err)
	}
	fresh, err := o.Load(t.Context())
	if err != nil || fresh.Revision != 3 {
		t.Fatal("explicit replacement reconciliation failed", err)
	}
	f.disabled(t, o, fresh, external)
}

func TestDeliveryOwnerPostgresIndependentCancelAfterVaultCommitRequiresRepair(t *testing.T) {
	f := ownerPGIndependentNewFixture(t)
	old, _ := f.seeded(t)
	o := f.owner(t, f.store)
	prior, err := o.Load(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	var calls int
	var rotated panelcrypto.TelegramTokenRef
	state, err := o.ChangeToken(ctx, 1, old.ChatID+1, func(c context.Context, ref panelcrypto.TelegramTokenRef) (panelcrypto.TelegramTokenRef, error) {
		calls++
		if ref != old.TokenRef {
			return panelcrypto.TelegramTokenRef{}, errors.New("incorrect exact prior reference")
		}
		var e error
		rotated, e = f.vault.Rotate(c, ref.ID, ref.Revision, []byte("2800:synthetic_OWNER_DB_AFTER_CANCEL"))
		if e == nil {
			cancel()
		}
		return rotated, e
	})
	if !errors.Is(err, ErrActivationCanceled) || state != (DeliveryLifecycleState{}) || calls != 1 {
		t.Fatal("canceled vault result retried or published", err)
	}
	persisted, err := f.store.Read(t.Context())
	if err != nil || persisted.Revision != 1 || persisted.Metadata != old || persisted.TokenCurrent {
		t.Fatal("vault commit did not leave old exact metadata stale", err)
	}
	if _, err := o.Pair(prior.Version); !errors.Is(err, ErrActivationStale) {
		t.Fatal("cancellation retained old marker", err)
	}
	if _, err := o.Load(t.Context()); !errors.Is(err, ErrDeliveryLifecycleMetadata) {
		t.Fatal("stale ref silently upgraded on load", err)
	}
	current, err := f.vault.Reference(t.Context())
	if err != nil || current != rotated || rotated.ID != old.TokenRef.ID || rotated.Revision != old.TokenRef.Revision+1 {
		t.Fatal("vault commit missing or replayed", err)
	}
	repair := DeliveryRestoreMetadata{ChatID: old.ChatID + 1, TokenRef: current}
	fixed, err := o.Set(t.Context(), 1, repair)
	if err != nil || fixed.Revision != 2 || calls != 1 {
		t.Fatal("explicit exact repair failed", err)
	}
	f.disabled(t, o, fixed, repair)
}

func TestDeliveryOwnerPostgresIndependentCompetingCASRefusesWithoutRebind(t *testing.T) {
	f := ownerPGIndependentNewFixture(t)
	old, _ := f.seeded(t)
	entered, release := make(chan struct{}), make(chan struct{})
	var once sync.Once
	unblock := func() { once.Do(func() { close(release) }) }
	defer unblock()
	var calls atomic.Int64
	wrapped := &ownerPGIndependentHookStore{base: f.store}
	wrapped.set = func(ctx context.Context, r int64, m DeliveryRestoreMetadata) (DeliveryMetadataSnapshot, error) {
		calls.Add(1)
		close(entered)
		<-release
		return f.store.Set(ctx, r, m)
	}
	o := f.owner(t, wrapped)
	prior, err := o.Load(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	wanted, external := old, old
	wanted.ChatID++
	external.ChatID += 2
	done := make(chan error, 1)
	go func() { _, e := o.Set(t.Context(), 1, wanted); done <- e }()
	ownerPGIndependentWait(t, entered)
	// This deliberately injects an out-of-band writer, which production's
	// exclusive lifecycle-owner contract prohibits. The losing CAS must fail.
	won, err := f.store.Set(t.Context(), 1, external)
	if err != nil || won.Revision != 2 {
		t.Fatal("competing synthetic CAS failed", err)
	}
	unblock()
	if err := ownerPGIndependentWait(t, done); !errors.Is(err, ErrDeliveryMetadataConflict) {
		t.Fatal("losing owner CAS accepted", err)
	}
	if calls.Load() != 1 {
		t.Fatal("losing write retried")
	}
	if _, err := o.Pair(prior.Version); !errors.Is(err, ErrActivationStale) {
		t.Fatal("loser retained a binding", err)
	}
	saved, err := f.store.Read(t.Context())
	if err != nil || saved.Revision != 2 || saved.Metadata != external {
		t.Fatal("whole winning tuple changed", err)
	}
	fresh, err := o.Load(t.Context())
	if err != nil || fresh.Revision != 2 {
		t.Fatal("explicit load failed", err)
	}
	f.disabled(t, o, fresh, external)
}
