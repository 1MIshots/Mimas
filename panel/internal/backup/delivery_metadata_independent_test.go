package backup

import (
	"context"
	"errors"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"

	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/schema"
	"github.com/jackc/pgx/v5/pgxpool"
)

// Independently derived integration cases use the application role and the
// actual existing token vault. Tokens and KEK are disposable synthetic data;
// no transport, route, archive, or worker is constructed.
func independentMetadataFixture(t *testing.T) (*DeliveryMetadataStore, *panelcrypto.TelegramTokenStore, *pgxpool.Pool) {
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
	path := filepath.Join(t.TempDir(), "synthetic-kek")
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
	return store, vault, app
}

func independentMetadataCreate(t *testing.T, vault *panelcrypto.TelegramTokenStore) DeliveryRestoreMetadata {
	t.Helper()
	ref, err := vault.Create(t.Context(), []byte("2600:synthetic_METADATA_INDEPENDENT"))
	if err != nil {
		t.Fatal(err)
	}
	return DeliveryRestoreMetadata{ChatID: 2600001, TokenRef: ref}
}

func TestDeliveryMetadataIndependentStartsEmptyAndReopensExactPair(t *testing.T) {
	store, vault, app := independentMetadataFixture(t)
	initial, err := store.Read(t.Context())
	if err != nil || initial.Revision != 0 || initial.Configured || initial.TokenCurrent || initial.Metadata != (DeliveryRestoreMetadata{}) {
		t.Fatal("new installation contains metadata or binding", err)
	}
	if md, err := store.Loader(t.Context()); err == nil || md != (DeliveryRestoreMetadata{}) {
		t.Fatal("empty installation resolved metadata")
	}
	md := independentMetadataCreate(t, vault)
	saved, err := store.Set(t.Context(), initial.Revision, md)
	if err != nil || saved.Revision != 1 || !saved.Configured || !saved.TokenCurrent || saved.Metadata != md {
		t.Fatal("set did not persist exact pair", err)
	}
	reopened, err := NewDeliveryMetadataStore(app)
	if err != nil {
		t.Fatal(err)
	}
	got, err := reopened.Read(t.Context())
	if err != nil || got != saved {
		t.Fatal("reopened store changed pair", err)
	}
	loaded, err := reopened.Loader(t.Context())
	if err != nil || loaded != md {
		t.Fatal("loader did not read exact committed pair", err)
	}
}

func TestDeliveryMetadataIndependentStaleTokenNeverResolvesReplacement(t *testing.T) {
	store, vault, _ := independentMetadataFixture(t)
	old := independentMetadataCreate(t, vault)
	saved, err := store.Set(t.Context(), 0, old)
	if err != nil {
		t.Fatal(err)
	}
	replacement, err := vault.Rotate(t.Context(), old.TokenRef.ID, old.TokenRef.Revision, []byte("2600:synthetic_METADATA_REPLACEMENT"))
	if err != nil {
		t.Fatal(err)
	}
	stale, err := store.Read(t.Context())
	if err != nil || stale.Revision != saved.Revision || !stale.Configured || stale.TokenCurrent || stale.Metadata != old {
		t.Fatal("stale snapshot relabelled replacement or lost CAS revision", err)
	}
	if md, err := store.Loader(t.Context()); err == nil || md != (DeliveryRestoreMetadata{}) {
		t.Fatal("stale loader resolved a credential")
	}
	if _, err := store.Set(t.Context(), stale.Revision, old); err == nil {
		t.Fatal("stale vault reference accepted")
	}
	fresh := DeliveryRestoreMetadata{ChatID: 2600002, TokenRef: replacement}
	next, err := store.Set(t.Context(), stale.Revision, fresh)
	if err != nil || next.Revision != saved.Revision+1 || next.Metadata != fresh || !next.TokenCurrent {
		t.Fatal("explicit CAS repair failed", err)
	}
	var used bool
	if err := vault.WithToken(t.Context(), old.TokenRef, func([]byte) error { used = true; return nil }); err == nil || used {
		t.Fatal("old credential reference reached callback")
	}
}

func TestDeliveryMetadataIndependentCASWritersPublishOnlyWholePair(t *testing.T) {
	store, vault, _ := independentMetadataFixture(t)
	md := independentMetadataCreate(t, vault)
	const writers = 8
	start := make(chan struct{})
	var wg sync.WaitGroup
	var successes atomic.Int32
	var winner atomic.Int64
	for n := 0; n < writers; n++ {
		wg.Add(1)
		go func(n int) {
			defer wg.Done()
			<-start
			candidate := md
			candidate.ChatID += int64(n)
			saved, err := store.Set(t.Context(), 0, candidate)
			if err == nil {
				successes.Add(1)
				winner.Store(candidate.ChatID)
				if saved.Revision != 1 || saved.Metadata != candidate || !saved.Configured || !saved.TokenCurrent {
					t.Error("writer observed torn pair")
				}
			}
		}(n)
	}
	close(start)
	wg.Wait()
	if successes.Load() != 1 {
		t.Fatalf("CAS winners: %d", successes.Load())
	}
	persisted, err := store.Read(t.Context())
	if err != nil || persisted.Revision != 1 || persisted.Metadata.ChatID != winner.Load() || persisted.Metadata.TokenRef != md.TokenRef {
		t.Fatal("persisted tuple does not match sole winner", err)
	}
}

func TestDeliveryMetadataIndependentClearPreventsCASABA(t *testing.T) {
	store, vault, _ := independentMetadataFixture(t)
	md := independentMetadataCreate(t, vault)
	saved, err := store.Set(t.Context(), 0, md)
	if err != nil {
		t.Fatal(err)
	}
	cleared, err := store.Clear(t.Context(), saved.Revision)
	if err != nil || cleared.Revision != 2 || cleared.Configured || cleared.TokenCurrent || cleared.Metadata != (DeliveryRestoreMetadata{}) {
		t.Fatal("clear reset revision or retained fields", err)
	}
	for _, revision := range []int64{0, saved.Revision} {
		if _, err := store.Set(t.Context(), revision, md); err == nil {
			t.Fatal("obsolete CAS accepted after clear")
		}
		if _, err := store.Clear(t.Context(), revision); err == nil {
			t.Fatal("obsolete clear accepted")
		}
	}
	loaded, err := store.Loader(t.Context())
	if err == nil || loaded != (DeliveryRestoreMetadata{}) {
		t.Fatal("cleared metadata reached loader")
	}
	rebound, err := store.Set(t.Context(), cleared.Revision, md)
	if err != nil || rebound.Revision != 3 || rebound.Metadata != md {
		t.Fatal("explicit rebinding failed", err)
	}
}

func TestDeliveryMetadataIndependentRestoreNeverPersistsActivation(t *testing.T) {
	store, vault, app := independentMetadataFixture(t)
	md := independentMetadataCreate(t, vault)
	if _, err := store.Set(t.Context(), 0, md); err != nil {
		t.Fatal(err)
	}
	var suspends, probes atomic.Int32
	boundary, err := NewDeliveryRestoreBoundary(activationTestAuth(activationTestAllow), settingsUnitProbe(func(context.Context, DeliverySettingsPair) error { probes.Add(1); return nil }), restoreUnitQueue(func() error { suspends.Add(1); return nil }))
	if err != nil {
		t.Fatal(err)
	}
	first, err := boundary.Load(t.Context(), store.Loader)
	if err != nil || boundary.EnabledFor(first) || probes.Load() != 0 {
		t.Fatal("load activated", err)
	}
	if err := boundary.Enable(t.Context(), first); err != nil || !boundary.EnabledFor(first) {
		t.Fatal("explicit activation failed", err)
	}
	reopened, err := NewDeliveryMetadataStore(app)
	if err != nil {
		t.Fatal(err)
	}
	second, err := boundary.Load(t.Context(), reopened.Loader)
	if err != nil || second == first || boundary.EnabledFor(first) || boundary.EnabledFor(second) || probes.Load() != 1 || suspends.Load() != 3 {
		t.Fatal("reopen/restore inherited activation", err)
	}
	if _, err := boundary.Pair(first); !errors.Is(err, ErrActivationStale) {
		t.Fatal("old restore marker survived")
	}
	// A stale exact token reference clears, rather than relabels, a binding.
	if _, err := vault.Rotate(t.Context(), md.TokenRef.ID, md.TokenRef.Revision, []byte("2600:synthetic_METADATA_AFTER_RESTORE")); err != nil {
		t.Fatal(err)
	}
	if _, err := boundary.Load(t.Context(), reopened.Loader); !errors.Is(err, ErrDeliveryRestoreLoad) {
		t.Fatal("stale loader accepted by restore boundary", err)
	}
	if _, err := boundary.Pair(second); !errors.Is(err, ErrActivationStale) {
		t.Fatal("failed load retained previous pair")
	}
}

func TestDeliveryMetadataIndependentCanceledWriteDoesNotChangeStoredState(t *testing.T) {
	store, vault, _ := independentMetadataFixture(t)
	md := independentMetadataCreate(t, vault)
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	if _, err := store.Set(ctx, 0, md); err == nil {
		t.Fatal("canceled set succeeded")
	}
	if _, err := store.Clear(ctx, 0); err == nil {
		t.Fatal("canceled clear succeeded")
	}
	after, err := store.Read(t.Context())
	if err != nil || after.Revision != 0 || after.Configured {
		t.Fatal("pre-canceled operation mutated state", err)
	}
}
