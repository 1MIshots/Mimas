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

// This is an actual Create -> encrypted archive -> Restore into an empty
// PostgreSQL database. The queue is a separate local ledger, not an archive
// part; its sender and the boundary authorizer/prober are inert test doubles.
// Production Restore does not wire a delivery boundary or register a worker.
func TestDeliveryArchiveRestorePopulatedCurrentPairStaysDisabled(t *testing.T) {
	dump := postgresDumpForTest(t)
	ctx := t.Context()
	source, owner, app, key := snapshotFixture(t)
	ring, err := panelcrypto.Open(ctx, app, key)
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
	initial, err := vault.Create(ctx, []byte("3000:synthetic_ARCHIVE_INITIAL"))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := store.Set(ctx, 0, DeliveryRestoreMetadata{ChatID: 300001, TokenRef: initial}); err != nil {
		t.Fatal(err)
	}
	archivedToken := []byte("3000:synthetic_ARCHIVE_ROTATED")
	archived, err := vault.Rotate(ctx, initial.ID, initial.Revision, archivedToken)
	if err != nil {
		t.Fatal(err)
	}
	metadata := DeliveryRestoreMetadata{ChatID: 300002, TokenRef: archived}
	saved, err := store.Set(ctx, 1, metadata)
	if err != nil || saved.Revision != 2 {
		t.Fatal("source metadata rotation failed", err)
	}
	keyPath := filepath.Join(t.TempDir(), "synthetic-archive-kek")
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
	ring, err = panelcrypto.Open(ctx, app, archiveKey)
	if err != nil {
		t.Fatal(err)
	}
	vault, err = panelcrypto.NewTelegramTokenStore(app, ring)
	if err != nil {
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
	result, err := Create(ctx, owner, source.OwnerURL, Options{
		Recipients: []string{first.Recipient().String(), second.Recipient().String()},
		Directory:  directory, TempDir: t.TempDir(), KEKFile: keyPath,
		PGDump: dump, PanelVersion: "synthetic-delivery-archive-restore",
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
	// Make the source newer after backup. Restore must retain the saved exact
	// pair, not discover or upgrade to this later vault/metadata revision.
	latest, err := vault.Rotate(ctx, archived.ID, archived.Revision, []byte("3000:synthetic_ARCHIVE_AFTER_BACKUP"))
	if err != nil {
		t.Fatal(err)
	}
	if _, err := store.Set(ctx, 2, DeliveryRestoreMetadata{ChatID: 300003, TokenRef: latest}); err != nil {
		t.Fatal(err)
	}

	targetURL, targetAppURL, targetPool := emptyTarget(t, source, "delivery_current")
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
	restoredApp, err := db.Open(ctx, targetAppURL)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(restoredApp.Close)
	restoredKey, err := panelcrypto.LoadKeyFile(target.KEKFile)
	if err != nil {
		t.Fatal(err)
	}
	restoredRing, err := panelcrypto.Open(ctx, restoredApp, restoredKey)
	if err != nil {
		t.Fatal(err)
	}
	restoredVault, err := panelcrypto.NewTelegramTokenStore(restoredApp, restoredRing)
	if err != nil {
		t.Fatal(err)
	}
	restoredStore, err := NewDeliveryMetadataStore(restoredApp)
	if err != nil {
		t.Fatal(err)
	}
	snapshot, err := restoredStore.Read(ctx)
	if err != nil || snapshot.Revision != 2 || !snapshot.Configured || !snapshot.TokenCurrent || snapshot.Metadata != metadata {
		t.Fatal("archive did not retain the exact populated metadata snapshot", err)
	}
	used := false
	if err := restoredVault.WithToken(ctx, archived, func(token []byte) error {
		used = true
		if !bytes.Equal(token, archivedToken) {
			t.Error("archive token differs from the saved revision")
		}
		return nil
	}); err != nil || !used {
		t.Fatal("restored KEK/vault could not open exact archived token", err)
	}
	for _, absent := range []panelcrypto.TelegramTokenRef{initial, latest} {
		called := false
		err := restoredVault.WithToken(ctx, absent, func([]byte) error { called = true; return nil })
		if !errors.Is(err, panelcrypto.ErrTelegramTokenUnavailable) || called {
			t.Fatal("restore silently used an unarchived token revision")
		}
	}

	// Model a separately preserved local ledger containing the verified archive.
	// It is NOT claimed to be included by Create or automatically loaded by Restore.
	queue, err := OpenDeliveryQueue(filepath.Join(t.TempDir(), "queue"), QueuePolicy{MaxAttempts: 2, BaseDelay: time.Second, MaxDelay: time.Minute})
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
	boundary := restoreScenarioNew(t, queue, func(context.Context, DeliverySettingsPair) error { probes.Add(1); return nil })
	prior, err := boundary.Load(ctx, func(context.Context) (DeliveryRestoreMetadata, error) {
		return DeliveryRestoreMetadata{ChatID: 300003, TokenRef: latest}, nil
	})
	if err != nil {
		t.Fatal(err)
	}
	if err := boundary.Enable(ctx, prior); err != nil {
		t.Fatal(err)
	}
	version, err := boundary.Load(ctx, restoredStore.Loader)
	if err != nil || version == (DeliveryPairVersion{}) || version == prior {
		t.Fatal("restored pair did not allocate a fresh marker", err)
	}
	pair, err := boundary.Pair(version)
	if err != nil || pair.ChatID != metadata.ChatID || pair.TokenRef != archived || boundary.EnabledFor(version) || boundary.EnabledFor(prior) {
		t.Fatal("restored metadata inherited approval or changed its exact pair", err)
	}
	if _, err := boundary.Pair(prior); !errors.Is(err, ErrActivationStale) {
		t.Fatal("pre-restore marker still resolved")
	}
	if probes.Load() != 1 || sends.Load() != 0 {
		t.Fatal("trusted reload probed or dispatched automatically")
	}
	if _, err := queue.RunDue(ctx, time.Now().Add(time.Hour)); !errors.Is(err, ErrQueueDisabled) {
		t.Fatal("restored load enabled queue")
	}
	entries := queue.Entries()
	if len(entries) != 1 || entries[0].Status != QueueSuspended || entries[0].Attempts != 0 || entries[0].Metadata.SHA256 != result.SHA256 {
		t.Fatal("restored load revived or replaced old pending ledger")
	}
	// Even a later explicit settings enable is not an implicit queue activation.
	if err := boundary.Enable(ctx, version); err != nil {
		t.Fatal(err)
	}
	if _, err := queue.RunDue(ctx, time.Now().Add(time.Hour)); !errors.Is(err, ErrQueueDisabled) {
		t.Fatal("settings enable activated queue")
	}
	// Deliberately model separate authorized queue activation without re-enqueue.
	// No verified in-memory snapshot may reappear from a suspended ledger row.
	if err := queue.Activate(sender); err != nil {
		t.Fatal(err)
	}
	if done, err := queue.RunDue(ctx, time.Now().Add(time.Hour)); err != nil || len(done) != 0 || sends.Load() != 0 {
		t.Fatal("old row replayed without explicit fresh enqueue", err)
	}
	if entries := queue.Entries(); len(entries) != 1 || entries[0].Status != QueueSuspended || entries[0].Attempts != 0 {
		t.Fatal("pending row/budget changed without a fresh snapshot")
	}
}
