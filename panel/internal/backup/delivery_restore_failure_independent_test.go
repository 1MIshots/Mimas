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
)

// Reset -> Restore -> explicit metadata Load is a test-only caller sequence.
// Restore does not own the delivery boundary, revoke it, or load its metadata.
// An unrelated generated identity tests ordinary archive refusal; this is not
// an attempt to weaken encryption or reconstruct missing key material.
func TestDeliveryRestoreIndependentWrongRecipientResetAndRetry(t *testing.T) {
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
	ref, err := vault.Create(ctx, []byte("3100:synthetic_RESTORE_RETRY_ONLY"))
	if err != nil {
		t.Fatal(err)
	}
	store, err := NewDeliveryMetadataStore(sourceApp)
	if err != nil {
		t.Fatal(err)
	}
	metadata := DeliveryRestoreMetadata{ChatID: 310001, TokenRef: ref}
	if _, err := store.Set(ctx, 0, metadata); err != nil {
		t.Fatal(err)
	}
	keyPath := filepath.Join(t.TempDir(), "synthetic-kek")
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
	wrong, err := age.GenerateX25519Identity()
	if err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	archive, err := Create(ctx, sourceOwner, source.OwnerURL, Options{
		Recipients: []string{first.Recipient().String(), second.Recipient().String()},
		Directory:  dir, TempDir: t.TempDir(), KEKFile: keyPath,
		PGDump: dump, PanelVersion: "synthetic-delivery-reset-before-restore",
	})
	if err != nil {
		t.Fatal(err)
	}
	ciphertext, err := os.ReadFile(archive.Path)
	if err != nil {
		t.Fatal(err)
	}
	prepared, err := archive.PrepareDelivery(ctx)
	if err != nil {
		t.Fatal(err)
	}

	queue := queueTestOpen(t, filepath.Join(t.TempDir(), "separate-ledger"))
	var probes, sends atomic.Int32
	sender := queueTestSender(func(context.Context, PreparedDelivery) (TelegramReceipt, error) {
		sends.Add(1)
		return TelegramReceipt{}, errors.New("synthetic sender must remain unreachable")
	})
	boundary := restoreScenarioNew(t, queue, func(context.Context, DeliverySettingsPair) error {
		probes.Add(1)
		return nil
	})
	old, err := boundary.Load(ctx, store.Loader)
	if err != nil {
		t.Fatal(err)
	}
	if err := boundary.Enable(ctx, old); err != nil {
		t.Fatal(err)
	}
	if !boundary.EnabledFor(old) || probes.Load() != 1 {
		t.Fatal("could not establish prior synthetic activation")
	}
	queueTestActivate(t, queue, sender)
	if entry := queueTestEnqueue(t, queue, prepared); entry.Status != QueuePending || entry.Attempts != 0 {
		t.Fatal("could not establish prior pending archive")
	}

	// The future caller must reset explicitly before invoking Restore. Neither
	// a failed attempt nor its successful retry may undo this earlier action.
	if err := boundary.Reset(); err != nil {
		t.Fatal(err)
	}
	ownerURL, appURL, targetOwner := emptyTarget(t, source, "delivery_retry")
	hostDir, target := hostFiles(t)
	target.DatabaseURL = ownerURL
	result, err := Restore(ctx, targetOwner, bytes.NewReader(ciphertext), []age.Identity{wrong}, archive.SHA256, target)
	if !errors.Is(err, ErrArchive) || result.RestoreID != "" {
		t.Fatal("unrelated identity was not refused before a usable restore")
	}
	assertEmptyDatabase(t, targetOwner)
	assertNoFiles(t, hostDir, target.TempDir)
	restoreScenarioNoOldPair(t, boundary, old)
	if probes.Load() != 1 || sends.Load() != 0 {
		t.Fatal("failed restore triggered a probe or send")
	}
	if _, err := queue.RunDue(ctx, time.Now().Add(24*time.Hour)); !errors.Is(err, ErrQueueDisabled) {
		t.Fatal("failed restore reactivated separate queue")
	}
	entry := queueTestEntry(t, queue)
	if entry.Status != QueueSuspended || entry.Attempts != 0 || entry.Metadata.SHA256 != archive.SHA256 {
		t.Fatal("failed restore lost the suspended archive identity or attempt budget")
	}
	// Model a separately authorized queue activation, not an automatic effect.
	// Even that action must not recover a suspended row's in-memory snapshot.
	queueTestActivate(t, queue, sender)
	if done := queueTestRun(t, queue, time.Now().Add(24*time.Hour)); len(done) != 0 || sends.Load() != 0 {
		t.Fatal("failed restore's old row replayed without fresh enqueue")
	}
	if err := queue.Disable(); err != nil {
		t.Fatal(err)
	}

	// Retry against the same still-empty database using an actual recipient.
	// A successful Restore itself must not reactivate the prior boundary.
	result, err = Restore(ctx, targetOwner, bytes.NewReader(ciphertext), []age.Identity{first}, archive.SHA256, target)
	if err != nil || result.RestoreID == "" {
		t.Fatal("correct-recipient retry did not complete", err)
	}
	restoreScenarioNoOldPair(t, boundary, old)
	if probes.Load() != 1 || sends.Load() != 0 {
		t.Fatal("successful restore implicitly changed delivery activation")
	}
	if _, err := queue.RunDue(ctx, time.Now().Add(24*time.Hour)); !errors.Is(err, ErrQueueDisabled) {
		t.Fatal("successful restore reactivated queue")
	}
	restoredApp, err := db.Open(ctx, appURL)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(restoredApp.Close)
	restoredStore, err := NewDeliveryMetadataStore(restoredApp)
	if err != nil {
		t.Fatal(err)
	}
	fresh, err := boundary.Load(ctx, restoredStore.Loader)
	if err != nil || fresh == (DeliveryPairVersion{}) || fresh == old {
		t.Fatal("explicit post-restore load did not allocate a fresh marker", err)
	}
	pair, err := boundary.Pair(fresh)
	if err != nil || pair.ChatID != metadata.ChatID || pair.TokenRef != ref || boundary.EnabledFor(fresh) {
		t.Fatal("explicit retry load changed metadata or inherited activation")
	}
	if probes.Load() != 1 || sends.Load() != 0 {
		t.Fatal("explicit disabled load probed or dispatched")
	}
	entry = queueTestEntry(t, queue)
	if entry.Status != QueueSuspended || entry.Attempts != 0 || entry.Metadata.SHA256 != archive.SHA256 {
		t.Fatal("successful retry revived or replaced old queue row")
	}
	assertNoFiles(t, target.TempDir)
}
