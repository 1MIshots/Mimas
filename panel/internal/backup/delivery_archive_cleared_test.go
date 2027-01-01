//go:build linux

package backup

import (
	"bytes"
	"context"
	"errors"
	"os"
	"path/filepath"
	"sync/atomic"
	"testing"
	"time"

	"filippo.io/age"
	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/recovery"
)

// A cleared metadata row is a versioned tombstone, not first-run state.
// This real archive scenario must not rediscover the still-present credential
// or pick up source configuration written after backup. The lifecycle owner is
// explicitly composed by this test, not automatically wired by Restore.
func TestDeliveryArchiveClearedMetadataRetainsTombstoneWithoutRebind(t *testing.T) {
	dump := postgresDumpForTest(t)
	ctx := t.Context()
	source, sourceOwner, sourceApp, key := snapshotFixture(t)
	ring, err := panelcrypto.Open(ctx, sourceApp, key)
	if err != nil {
		t.Fatal(err)
	}
	vault, err := panelcrypto.NewTelegramTokenStore(sourceApp, ring)
	if err != nil {
		t.Fatal(err)
	}
	store, err := NewDeliveryMetadataStore(sourceApp)
	if err != nil {
		t.Fatal(err)
	}
	token := []byte("3100:synthetic_ARCHIVE_CLEARED")
	ref, err := vault.Create(ctx, token)
	if err != nil {
		t.Fatal(err)
	}
	old := DeliveryRestoreMetadata{ChatID: 310001, TokenRef: ref}
	if _, err := store.Set(ctx, 0, old); err != nil {
		t.Fatal(err)
	}
	cleared, err := store.Clear(ctx, 1)
	if err != nil || cleared != (DeliveryMetadataSnapshot{Revision: 2}) {
		t.Fatal("source clear did not retain the CAS tombstone", err)
	}

	keyPath := filepath.Join(t.TempDir(), "synthetic-cleared-kek")
	if err := panelcrypto.InitKeyFile(keyPath); err != nil {
		t.Fatal(err)
	}
	archiveKey, err := panelcrypto.LoadKeyFile(keyPath)
	if err != nil {
		t.Fatal(err)
	}
	if err := ring.RotateKEK(ctx, archiveKey); err != nil {
		t.Fatal(err)
	}
	first, err := age.GenerateX25519Identity()
	if err != nil {
		t.Fatal(err)
	}
	second, err := age.GenerateX25519Identity()
	if err != nil {
		t.Fatal(err)
	}
	directory := t.TempDir()
	if err := os.Chmod(directory, 0700); err != nil {
		t.Fatal(err)
	}
	result, err := Create(ctx, sourceOwner, source.OwnerURL, Options{
		Recipients: []string{first.Recipient().String(), second.Recipient().String()},
		Directory:  directory, TempDir: t.TempDir(), KEKFile: keyPath,
		PGDump: dump, PanelVersion: "synthetic-cleared-delivery-archive",
	})
	if err != nil {
		t.Fatal(err)
	}
	ciphertext, err := os.ReadFile(result.Path)
	if err != nil {
		t.Fatal(err)
	}
	prepared, err := result.PrepareDelivery(ctx)
	if err != nil {
		t.Fatal(err)
	}
	// The live source changes after backup. It is not a restore input.
	if _, err := store.Set(ctx, 2, DeliveryRestoreMetadata{ChatID: 310002, TokenRef: ref}); err != nil {
		t.Fatal(err)
	}

	targetURL, appURL, targetPool := emptyTarget(t, source, "delivery_cleared")
	_, target := hostFiles(t)
	target.DatabaseURL = targetURL
	restored, err := Restore(ctx, targetPool, bytes.NewReader(ciphertext), []age.Identity{first}, result.SHA256, target)
	if err != nil {
		t.Fatal(err)
	}
	mark, err := recovery.Current(ctx, targetPool)
	if err != nil || mark == nil || mark.RestoreID != restored.RestoreID || mark.BackupSHA256 != result.SHA256 {
		t.Fatal("actual restore did not enter the expected recovery mode", err)
	}
	assertNoFiles(t, target.TempDir)
	app, err := db.Open(ctx, appURL)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(app.Close)
	restoredKey, err := panelcrypto.LoadKeyFile(target.KEKFile)
	if err != nil {
		t.Fatal(err)
	}
	restoredRing, err := panelcrypto.Open(ctx, app, restoredKey)
	if err != nil {
		t.Fatal(err)
	}
	restoredVault, err := panelcrypto.NewTelegramTokenStore(app, restoredRing)
	if err != nil {
		t.Fatal(err)
	}
	restoredStore, err := NewDeliveryMetadataStore(app)
	if err != nil {
		t.Fatal(err)
	}
	snapshot, err := restoredStore.Read(ctx)
	if err != nil || snapshot != (DeliveryMetadataSnapshot{Revision: 2}) {
		t.Fatal("archive resurrected cleared metadata or lost its revision", err)
	}
	if _, err := restoredStore.Loader(ctx); !errors.Is(err, ErrDeliveryMetadataUnavailable) {
		t.Fatal("unconfigured restored row loaded as settings", err)
	}
	used := false
	if err := restoredVault.WithToken(ctx, ref, func(value []byte) error {
		used = bytes.Equal(value, token)
		return nil
	}); err != nil || !used {
		t.Fatal("retained synthetic credential did not survive the actual archive", err)
	}

	// Model the separately preserved local ledger; it is not an archive part.
	queue, err := OpenDeliveryQueue(filepath.Join(t.TempDir(), "queue"), queueTestPolicy())
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = queue.Close() })
	var sends, probes atomic.Int32
	sender := queueTestSender(func(context.Context, PreparedDelivery) (TelegramReceipt, error) {
		sends.Add(1)
		return TelegramReceipt{}, errors.New("synthetic sender must remain unreachable")
	})
	if err := queue.Activate(sender); err != nil {
		t.Fatal(err)
	}
	if entry, err := queue.Enqueue(ctx, prepared); err != nil || entry.Status != QueuePending {
		t.Fatal("could not seed separate pending ledger", err)
	}
	principal, confirmation := &ownerPGPrincipal{}, &ownerPGConfirmation{}
	admin, err := NewConfirmedDeliveryAdmin(principal, confirmation)
	if err != nil {
		t.Fatal(err)
	}
	owner, err := NewDeliveryLifecycleOwner(admin, settingsScenarioProber(func(context.Context, DeliverySettingsPair) error {
		probes.Add(1)
		return errors.New("synthetic probe must remain unreachable")
	}), queue, restoredStore)
	if err != nil {
		t.Fatal(err)
	}
	state, err := owner.Load(ctx)
	if err != nil || state != (DeliveryLifecycleState{Revision: 2}) {
		t.Fatal("empty restored configuration was rebound or lost its CAS revision", err)
	}
	if principal.calls.Load() != 0 || confirmation.calls.Load() != 0 {
		t.Fatal("trusted empty load attempted request authorization")
	}
	if _, err := owner.Pair(state.Version); err == nil {
		t.Fatal("unconfigured tombstone resolved a pair")
	}
	// A request captured before Clear cannot resurrect settings after Restore.
	for _, stale := range []int64{0, 1} {
		if failed, err := owner.Set(ctx, stale, old); !errors.Is(err, ErrDeliveryMetadataConflict) || failed != (DeliveryLifecycleState{}) {
			t.Fatal("stale pre-clear CAS resurrected restored settings", err)
		}
		got, err := restoredStore.Read(ctx)
		if err != nil || got != snapshot {
			t.Fatal("failed CAS changed restored tombstone", err)
		}
	}
	// Only a fresh explicit authorized choice at the archived revision rebinds.
	configured, err := owner.Set(ctx, 2, old)
	if err != nil || configured.Revision != 3 || !configured.Configured || configured.Version == (DeliveryPairVersion{}) {
		t.Fatal("explicit configuration did not advance restored tombstone", err)
	}
	pair, err := owner.Pair(configured.Version)
	if err != nil || pair.ChatID != old.ChatID || pair.TokenRef != ref || owner.boundary.EnabledFor(configured.Version) {
		t.Fatal("explicit configuration changed pair or enabled delivery", err)
	}
	if _, err := queue.RunDue(ctx, time.Now().Add(time.Hour)); !errors.Is(err, ErrQueueDisabled) {
		t.Fatal("lifecycle load/write activated queue", err)
	}
	if err := queue.Activate(sender); err != nil {
		t.Fatal(err)
	}
	if done, err := queue.RunDue(ctx, time.Now().Add(time.Hour)); err != nil || len(done) != 0 {
		t.Fatal("old local row replayed without fresh enqueue", err)
	}
	entries := queue.Entries()
	if len(entries) != 1 || entries[0].Status != QueueSuspended || entries[0].Attempts != 0 || entries[0].Metadata.SHA256 != result.SHA256 || sends.Load() != 0 || probes.Load() != 0 {
		t.Fatal("cleared restore or explicit rebind revived work or contacted a destination")
	}
}
