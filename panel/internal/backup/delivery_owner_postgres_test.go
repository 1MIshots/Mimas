package backup

import (
	"bytes"
	"context"
	"errors"
	"path/filepath"
	"sync/atomic"
	"testing"

	"github.com/1mishots/mimas/panel/internal/auth"
	tokencrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/schema"
	"github.com/jackc/pgx/v5/pgxpool"
)

// This suite uses the real encrypted vault and metadata store under the normal
// application role. Every credential/key is disposable synthetic data. The
// queue, current principal and confirmation are test doubles; no network,
// archive, activation, worker or real session is constructed.
type ownerPGQueue struct {
	calls atomic.Int32
	fail  atomic.Bool
}

func (q *ownerPGQueue) Disable() error {
	q.calls.Add(1)
	if q.fail.Load() {
		return errors.New("synthetic suspension failure")
	}
	return nil
}

type ownerPGPrincipal struct {
	calls    atomic.Int32
	readOnly atomic.Bool
}

func (p *ownerPGPrincipal) ResolveDeliveryPrincipal(ctx context.Context) (auth.Principal, error) {
	p.calls.Add(1)
	if err := ctx.Err(); err != nil {
		return auth.Principal{}, err
	}
	role := auth.RoleAdministrator
	if p.readOnly.Load() {
		role = auth.RoleReadOnly
	}
	return auth.Principal{Kind: auth.KindSession, Stage: auth.StageFull, Role: role,
		AdminID: "synthetic-owner-db-admin", CredentialID: "synthetic-owner-db-session"}, nil
}

type ownerPGConfirmation struct{ calls atomic.Int32 }

func (c *ownerPGConfirmation) Confirmed(ctx context.Context, p auth.Principal) (bool, error) {
	c.calls.Add(1)
	return p.Kind == auth.KindSession && p.Stage == auth.StageFull && p.CredentialID == "synthetic-owner-db-session", ctx.Err()
}

type ownerPGProbe struct{ t *testing.T }

func (p ownerPGProbe) ProbeDeliverySettings(context.Context, DeliverySettingsPair) error {
	p.t.Error("disabled owner unexpectedly probed a destination")
	return errors.New("synthetic probe forbidden")
}

// Only the return after an actual committed SQL statement is intercepted.
// This models an uncertain acknowledgement, not a physical connection loss.
type ownerPGObservedStore struct {
	real                *DeliveryMetadataStore
	queue               *ownerPGQueue
	reads, sets, clears atomic.Int32
	afterSet            func()
	afterClear          func()
	loseSetReply        bool
	loseClearReply      bool
}

func (s *ownerPGObservedStore) suspended() error {
	if s.queue.calls.Load() < 2 || s.queue.fail.Load() {
		return errors.New("storage reached before operation suspension")
	}
	return nil
}

func (s *ownerPGObservedStore) Read(ctx context.Context) (DeliveryMetadataSnapshot, error) {
	s.reads.Add(1)
	if err := s.suspended(); err != nil {
		return DeliveryMetadataSnapshot{}, err
	}
	return s.real.Read(ctx)
}

func (s *ownerPGObservedStore) Set(ctx context.Context, rev int64, md DeliveryRestoreMetadata) (DeliveryMetadataSnapshot, error) {
	s.sets.Add(1)
	if err := s.suspended(); err != nil {
		return DeliveryMetadataSnapshot{}, err
	}
	value, err := s.real.Set(ctx, rev, md)
	if err != nil {
		return value, err
	}
	if s.afterSet != nil {
		s.afterSet()
	}
	if s.loseSetReply {
		return DeliveryMetadataSnapshot{}, errors.New("SYNTHETIC_REPLY_LOST_AFTER_COMMIT")
	}
	return value, nil
}

func (s *ownerPGObservedStore) Clear(ctx context.Context, rev int64) (DeliveryMetadataSnapshot, error) {
	s.clears.Add(1)
	if err := s.suspended(); err != nil {
		return DeliveryMetadataSnapshot{}, err
	}
	value, err := s.real.Clear(ctx, rev)
	if err != nil {
		return value, err
	}
	if s.afterClear != nil {
		s.afterClear()
	}
	if s.loseClearReply {
		return DeliveryMetadataSnapshot{}, errors.New("SYNTHETIC_REPLY_LOST_AFTER_COMMIT")
	}
	return value, nil
}

type ownerPGFixture struct {
	t            *testing.T
	appURL       string
	keyPath      string
	app          *pgxpool.Pool
	vault        *tokencrypto.TelegramTokenStore
	store        *DeliveryMetadataStore
	observed     *ownerPGObservedStore
	queue        *ownerPGQueue
	principal    *ownerPGPrincipal
	confirmation *ownerPGConfirmation
	admin        *ConfirmedDeliveryAdmin
	owner        *DeliveryLifecycleOwner
}

func newOwnerPGFixture(t *testing.T) *ownerPGFixture {
	t.Helper()
	d := dbtest.Fresh(t)
	if _, err := schema.Migrate(t.Context(), d.OwnerURL); err != nil {
		t.Fatal(err)
	}
	f := &ownerPGFixture{t: t, appURL: d.AppURL, keyPath: filepath.Join(t.TempDir(), "synthetic-owner-kek"),
		queue: &ownerPGQueue{}, principal: &ownerPGPrincipal{}, confirmation: &ownerPGConfirmation{}}
	if err := tokencrypto.InitKeyFile(f.keyPath); err != nil {
		t.Fatal(err)
	}
	f.app, f.vault, f.store = f.open()
	f.observed = &ownerPGObservedStore{real: f.store, queue: f.queue}
	var err error
	f.admin, err = NewConfirmedDeliveryAdmin(f.principal, f.confirmation)
	if err != nil {
		t.Fatal(err)
	}
	f.owner, err = NewDeliveryLifecycleOwner(f.admin, ownerPGProbe{t}, f.queue, f.observed)
	if err != nil || f.queue.calls.Load() != 1 {
		t.Fatal("owner construction did not suspend the queue", err)
	}
	return f
}

func (f *ownerPGFixture) open() (*pgxpool.Pool, *tokencrypto.TelegramTokenStore, *DeliveryMetadataStore) {
	f.t.Helper()
	app, err := db.Open(f.t.Context(), f.appURL)
	if err != nil {
		f.t.Fatal(err)
	}
	f.t.Cleanup(app.Close)
	key, err := tokencrypto.LoadKeyFile(f.keyPath)
	if err != nil {
		f.t.Fatal(err)
	}
	ring, err := tokencrypto.Open(f.t.Context(), app, key)
	if err != nil {
		f.t.Fatal(err)
	}
	vault, err := tokencrypto.NewTelegramTokenStore(app, ring)
	if err != nil {
		f.t.Fatal(err)
	}
	store, err := NewDeliveryMetadataStore(app)
	if err != nil {
		f.t.Fatal(err)
	}
	return app, vault, store
}

func (f *ownerPGFixture) create() (DeliveryLifecycleState, tokencrypto.TelegramTokenRef) {
	f.t.Helper()
	var ref tokencrypto.TelegramTokenRef
	var calls int
	state, err := f.owner.ChangeToken(f.t.Context(), 0, 280001, func(ctx context.Context, old tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error) {
		calls++
		if old != (tokencrypto.TelegramTokenRef{}) || f.queue.calls.Load() != 2 {
			f.t.Error("create received a previous reference or ran before suspension")
		}
		var err error
		ref, err = f.vault.Create(ctx, []byte("2800:synthetic_OWNER_DB_INITIAL"))
		return ref, err
	})
	if err != nil || calls != 1 || state.Revision != 1 || ref.Revision != 1 || !state.Configured {
		f.t.Fatal("owner did not persist initial credential metadata exactly once", err)
	}
	f.disabled(state, DeliveryRestoreMetadata{ChatID: 280001, TokenRef: ref})
	return state, ref
}

func (f *ownerPGFixture) disabled(state DeliveryLifecycleState, want DeliveryRestoreMetadata) {
	f.t.Helper()
	pair, err := f.owner.Pair(state.Version)
	if err != nil || pair.ChatID != want.ChatID || pair.TokenRef != want.TokenRef || f.owner.boundary.EnabledFor(state.Version) {
		f.t.Fatal("owner published wrong metadata or enabled delivery", err)
	}
}

func (f *ownerPGFixture) noPair(old DeliveryPairVersion) {
	f.t.Helper()
	if _, err := f.owner.Pair(old); err == nil {
		f.t.Fatal("failed operation retained an old binding")
	}
}

func ownerPGAssertToken(t *testing.T, vault *tokencrypto.TelegramTokenStore, ref tokencrypto.TelegramTokenRef, want string) {
	t.Helper()
	var used bool
	if err := vault.WithToken(t.Context(), ref, func(value []byte) error {
		used = bytes.Equal(value, []byte(want))
		return nil
	}); err != nil || !used {
		t.Fatal("exact synthetic credential did not decrypt through existing vault", err)
	}
}

func TestDeliveryOwnerPostgresCreateRotateClear(t *testing.T) {
	f := newOwnerPGFixture(t)
	state, old := f.create()
	var next tokencrypto.TelegramTokenRef
	var calls int
	rotated, err := f.owner.ChangeToken(t.Context(), state.Revision, 280002, func(ctx context.Context, got tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error) {
		calls++
		if got != old || f.queue.calls.Load() != 3 {
			t.Error("rotation lost exact prior ref or operation suspension")
		}
		var err error
		next, err = f.vault.Rotate(ctx, got.ID, got.Revision, []byte("2800:synthetic_OWNER_DB_ROTATED"))
		return next, err
	})
	if err != nil || calls != 1 || next.ID != old.ID || next.Revision != 2 || rotated.Revision != 2 || rotated.Version == state.Version {
		t.Fatal("rotation did not advance exact reference and metadata revision", err)
	}
	f.disabled(rotated, DeliveryRestoreMetadata{ChatID: 280002, TokenRef: next})
	f.noPair(state.Version)
	ownerPGAssertToken(t, f.vault, next, "2800:synthetic_OWNER_DB_ROTATED")
	var used bool
	if err := f.vault.WithToken(t.Context(), old, func([]byte) error { used = true; return nil }); err == nil || used {
		t.Fatal("stale ref reached token callback")
	}
	if f.principal.calls.Load() != 6 || f.confirmation.calls.Load() != 6 {
		t.Fatal("create/rotate did not revalidate confirmed administrator three times each")
	}
	cleared, err := f.owner.Clear(t.Context(), rotated.Revision)
	if err != nil || cleared != (DeliveryLifecycleState{Revision: 3}) {
		t.Fatal("clear did not retain the independent CAS counter", err)
	}
	f.noPair(rotated.Version)
	snapshot, err := f.store.Read(t.Context())
	if err != nil || snapshot != (DeliveryMetadataSnapshot{Revision: 3}) {
		t.Fatal("clear left persisted destination metadata", err)
	}
	if ref, err := f.vault.Reference(t.Context()); err != nil || ref != next {
		t.Fatal("clear deleted or relabelled the persisted credential", err)
	}
}

func TestDeliveryOwnerPostgresStaleReferenceRequiresExplicitRepair(t *testing.T) {
	f := newOwnerPGFixture(t)
	state, old := f.create()
	// An out-of-band rotation deliberately models a broken exclusive-writer
	// contract. It may immediately invalidate an earlier SQL snapshot.
	next, err := f.vault.Rotate(t.Context(), old.ID, old.Revision, []byte("2800:synthetic_OWNER_DB_EXTERNAL"))
	if err != nil {
		t.Fatal(err)
	}
	if got, err := f.owner.Load(t.Context()); err != ErrDeliveryLifecycleMetadata || got != (DeliveryLifecycleState{}) {
		t.Fatal("stale metadata silently loaded the current credential", err)
	}
	f.noPair(state.Version)
	snapshot, err := f.store.Read(t.Context())
	if err != nil || snapshot.Revision != 1 || snapshot.TokenCurrent || snapshot.Metadata.TokenRef != old {
		t.Fatal("stale stored metadata lost its exact repair reference", err)
	}
	var calls int
	if _, err := f.owner.ChangeToken(t.Context(), 1, 280002, func(context.Context, tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error) {
		calls++
		return next, nil
	}); err != ErrDeliveryLifecycleMetadata || calls != 0 {
		t.Fatal("stale metadata invoked another credential write", err)
	}
	if _, err := f.owner.Set(t.Context(), 1, snapshot.Metadata); err != ErrDeliveryMetadataConflict {
		t.Fatal("old credential passed the real metadata CAS exact-ref check", err)
	}
	want := DeliveryRestoreMetadata{ChatID: 280003, TokenRef: next}
	repaired, err := f.owner.Set(t.Context(), 1, want)
	if err != nil || repaired.Revision != 2 {
		t.Fatal("explicit known-ref repair failed", err)
	}
	f.disabled(repaired, want)
}

func TestDeliveryOwnerPostgresUncertainMetadataCommit(t *testing.T) {
	for _, operation := range []string{"set", "clear"} {
		t.Run(operation, func(t *testing.T) {
			f := newOwnerPGFixture(t)
			state, ref := f.create()
			beforeReads := f.observed.reads.Load()
			var got DeliveryLifecycleState
			var err error
			if operation == "set" {
				f.observed.loseSetReply = true
				got, err = f.owner.Set(t.Context(), 1, DeliveryRestoreMetadata{ChatID: 280004, TokenRef: ref})
			} else {
				f.observed.loseClearReply = true
				got, err = f.owner.Clear(t.Context(), 1)
			}
			if err != ErrDeliveryLifecycleMetadata || got != (DeliveryLifecycleState{}) || f.observed.reads.Load() != beforeReads+1 {
				t.Fatal("uncertain metadata commit was retried or automatically reconciled", err)
			}
			if (operation == "set" && f.observed.sets.Load() != 2) || (operation == "clear" && f.observed.clears.Load() != 1) {
				t.Fatal("uncertain metadata write was not invoked exactly once")
			}
			f.noPair(state.Version)
			snapshot, err := f.store.Read(t.Context())
			if err != nil || snapshot.Revision != 2 || snapshot.Configured != (operation == "set") {
				t.Fatal("test wrapper did not persist before losing acknowledgement", err)
			}
			f.observed.loseSetReply, f.observed.loseClearReply = false, false
			loaded, err := f.owner.Load(t.Context()) // Explicit reconciliation only.
			if err != nil || loaded.Revision != 2 || loaded.Configured != snapshot.Configured {
				t.Fatal("explicit reconciliation did not reflect committed state", err)
			}
			if operation == "set" {
				f.disabled(loaded, snapshot.Metadata)
			} else if loaded.Version != (DeliveryPairVersion{}) {
				t.Fatal("cleared tuple acquired a binding")
			}
		})
	}
}

func TestDeliveryOwnerPostgresUncertainVaultCommit(t *testing.T) {
	f := newOwnerPGFixture(t)
	state, old := f.create()
	beforeSets := f.observed.sets.Load()
	var committed tokencrypto.TelegramTokenRef
	var calls int
	got, err := f.owner.ChangeToken(t.Context(), 1, 280005, func(ctx context.Context, prior tokencrypto.TelegramTokenRef) (tokencrypto.TelegramTokenRef, error) {
		calls++
		var err error
		committed, err = f.vault.Rotate(ctx, prior.ID, prior.Revision, []byte("2800:synthetic_OWNER_DB_UNCERTAIN"))
		if err != nil {
			return tokencrypto.TelegramTokenRef{}, err
		}
		return tokencrypto.TelegramTokenRef{}, errors.New("SYNTHETIC_VAULT_REPLY_LOST_AFTER_COMMIT")
	})
	if err != ErrDeliveryLifecycleMetadata || got != (DeliveryLifecycleState{}) || calls != 1 || f.observed.sets.Load() != beforeSets {
		t.Fatal("uncertain credential write retried or changed metadata", err)
	}
	f.noPair(state.Version)
	snapshot, err := f.store.Read(t.Context())
	if err != nil || snapshot.Revision != 1 || snapshot.TokenCurrent || snapshot.Metadata.TokenRef != old {
		t.Fatal("uncertain vault commit was not retained as stale exact metadata", err)
	}
	if _, err := f.owner.Load(t.Context()); err != ErrDeliveryLifecycleMetadata {
		t.Fatal("explicit Load guessed a replacement after ambiguous rotation", err)
	}
	ref, err := f.vault.Reference(t.Context())
	if err != nil || ref != committed || ref.Revision != old.Revision+1 {
		t.Fatal("explicit vault reference did not observe committed rotation", err)
	}
	repaired, err := f.owner.Set(t.Context(), 1, DeliveryRestoreMetadata{ChatID: 280005, TokenRef: ref})
	if err != nil || repaired.Revision != 2 {
		t.Fatal("explicit metadata repair failed", err)
	}
	f.disabled(repaired, DeliveryRestoreMetadata{ChatID: 280005, TokenRef: ref})
	ownerPGAssertToken(t, f.vault, ref, "2800:synthetic_OWNER_DB_UNCERTAIN")
}

func TestDeliveryOwnerPostgresReopenStartsDisabled(t *testing.T) {
	f := newOwnerPGFixture(t)
	state, ref := f.create()
	if err := f.owner.Reset(); err != nil {
		t.Fatal(err)
	}
	f.app.Close()
	app, vault, store := f.open() // New connection pool and Ring with the same test KEK.
	var envelope []byte
	if err := app.QueryRow(t.Context(), `SELECT token_envelope FROM mimas.backup_telegram_tokens WHERE id=$1`, ref.ID).Scan(&envelope); err != nil || bytes.Contains(envelope, []byte("synthetic_OWNER_DB_INITIAL")) {
		t.Fatal("vault did not reopen encrypted credential storage", err)
	}
	q := &ownerPGQueue{}
	reopened, err := NewDeliveryLifecycleOwner(f.admin, ownerPGProbe{t}, q, store)
	if err != nil || q.calls.Load() != 1 {
		t.Fatal("new owner did not suspend before loading", err)
	}
	if _, err := reopened.Pair(state.Version); err == nil {
		t.Fatal("new process accepted a previous in-memory version")
	}
	loaded, err := reopened.Load(t.Context())
	if err != nil || !loaded.Configured || loaded.Version == state.Version || loaded.Revision != 1 || reopened.boundary.EnabledFor(loaded.Version) {
		t.Fatal("reopened metadata did not get a fresh disabled version", err)
	}
	pair, err := reopened.Pair(loaded.Version)
	if err != nil || pair.ChatID != 280001 || pair.TokenRef != ref {
		t.Fatal("reopened owner changed the persisted tuple", err)
	}
	ownerPGAssertToken(t, vault, ref, "2800:synthetic_OWNER_DB_INITIAL")
}

func TestDeliveryOwnerPostgresRefusalBeforeAndAfterPersistence(t *testing.T) {
	for _, stage := range []string{"suspend", "administrator", "administrator_after_commit"} {
		t.Run(stage, func(t *testing.T) {
			f := newOwnerPGFixture(t)
			state, ref := f.create()
			beforeSets, beforeReads := f.observed.sets.Load(), f.observed.reads.Load()
			wantErr := ErrActivationDenied
			switch stage {
			case "suspend":
				f.queue.fail.Store(true)
				wantErr = ErrDeliveryRestoreSuspend
			case "administrator":
				f.principal.readOnly.Store(true)
			case "administrator_after_commit":
				f.observed.afterSet = func() { f.principal.readOnly.Store(true) }
			}
			got, err := f.owner.Set(t.Context(), 1, DeliveryRestoreMetadata{ChatID: 280006, TokenRef: ref})
			if err != wantErr || got != (DeliveryLifecycleState{}) {
				t.Fatal("refusal was not fail-closed", err)
			}
			f.noPair(state.Version)
			snapshot, err := f.store.Read(t.Context())
			if err != nil {
				t.Fatal(err)
			}
			if stage == "administrator_after_commit" {
				if snapshot.Revision != 2 || snapshot.Metadata.ChatID != 280006 || f.observed.sets.Load() != beforeSets+1 || f.observed.reads.Load() != beforeReads+1 {
					t.Fatal("postcommit refusal did not leave persisted state unbound")
				}
			} else if snapshot.Revision != 1 || snapshot.Metadata.ChatID != 280001 || f.observed.sets.Load() != beforeSets || f.observed.reads.Load() != beforeReads {
				t.Fatal("refused operation reached persistence")
			}
		})
	}
}
