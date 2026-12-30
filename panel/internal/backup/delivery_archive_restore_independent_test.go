package backup

import (
	"bytes"
	"context"
	"errors"
	"os"
	"path/filepath"
	"testing"

	"filippo.io/age"
	tokencrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"github.com/1mishots/mimas/panel/internal/db"
)

// These are inert authorizer/probe/queue dependencies, not an Administrator
// session, Telegram client or running delivery worker.
type archiveIndependentGate struct{ disables, probes int }

func (g *archiveIndependentGate) Disable() error { g.disables++; return nil }
func (g *archiveIndependentGate) AuthorizeDeliveryActivation(ctx context.Context, _ DeliveryPairVersion) error {
	return ctx.Err()
}
func (g *archiveIndependentGate) ProbeDeliverySettings(ctx context.Context, _ DeliverySettingsPair) error {
	g.probes++
	return ctx.Err()
}

// A real archive can legitimately contain a stale metadata reference: vault
// rotation and metadata writes are separate transactions. Restore must preserve
// that state, never silently bind the archived replacement credential.
func TestDeliveryArchiveIndependentStaleReferenceRequiresExplicitRepair(t *testing.T) {
	dump := postgresDumpForTest(t)
	ctx := t.Context()
	d, owner, app, key := snapshotFixture(t)
	ring, err := tokencrypto.Open(ctx, app, key)
	if err != nil {
		t.Fatal(err)
	}
	vault, err := tokencrypto.NewTelegramTokenStore(app, ring)
	if err != nil {
		t.Fatal(err)
	}
	store, err := NewDeliveryMetadataStore(app)
	if err != nil {
		t.Fatal(err)
	}
	old, err := vault.Create(ctx, []byte("3000:synthetic_archive_stale_old"))
	if err != nil {
		t.Fatal(err)
	}
	md := DeliveryRestoreMetadata{ChatID: 300001, TokenRef: old}
	if _, err := store.Set(ctx, 0, md); err != nil {
		t.Fatal(err)
	}
	wantToken := []byte("3000:synthetic_archive_stale_new")
	current, err := vault.Rotate(ctx, old.ID, old.Revision, wantToken)
	if err != nil {
		t.Fatal(err)
	}
	before, err := store.Read(ctx)
	if err != nil || before.Revision != 1 || !before.Configured || before.TokenCurrent || before.Metadata != md {
		t.Fatal("source did not retain the expected stale metadata", err)
	}
	kekPath := filepath.Join(t.TempDir(), "synthetic-kek")
	if err := tokencrypto.InitKeyFile(kekPath); err != nil {
		t.Fatal(err)
	}
	backupKey, err := tokencrypto.LoadKeyFile(kekPath)
	if err != nil {
		t.Fatal(err)
	}
	if err := ring.RotateKEK(ctx, backupKey); err != nil {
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
	result, err := Create(ctx, owner, d.OwnerURL, Options{
		Recipients: []string{first.Recipient().String(), second.Recipient().String()},
		KEKFile:    kekPath, Directory: directory, TempDir: t.TempDir(), PGDump: dump,
		PanelVersion: "synthetic-stale-delivery-archive",
	})
	if err != nil {
		t.Fatal(err)
	}
	ciphertext, err := os.ReadFile(result.Path)
	if err != nil {
		t.Fatal(err)
	}
	ownerURL, appURL, targetOwner := emptyTarget(t, d, "stale_delivery")
	_, target := hostFiles(t)
	target.DatabaseURL = ownerURL
	restored, err := Restore(ctx, targetOwner, bytes.NewReader(ciphertext), []age.Identity{first}, result.SHA256, target)
	if err != nil {
		t.Fatal(err)
	}
	var marked string
	if err := targetOwner.QueryRow(ctx, `SELECT restore_id::text FROM mimas.recovery_mode`).Scan(&marked); err != nil || marked != restored.RestoreID {
		t.Fatal("actual restored database lacks its fresh recovery mark", err)
	}
	targetApp, err := db.Open(ctx, appURL)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(targetApp.Close)
	restoredKey, err := tokencrypto.LoadKeyFile(target.KEKFile)
	if err != nil {
		t.Fatal(err)
	}
	restoredRing, err := tokencrypto.Open(ctx, targetApp, restoredKey)
	if err != nil {
		t.Fatal(err)
	}
	restoredVault, err := tokencrypto.NewTelegramTokenStore(targetApp, restoredRing)
	if err != nil {
		t.Fatal(err)
	}
	restoredStore, err := NewDeliveryMetadataStore(targetApp)
	if err != nil {
		t.Fatal(err)
	}
	got, err := restoredStore.Read(ctx)
	if err != nil || got.Revision != before.Revision || !got.Configured || got.TokenCurrent || got.Metadata != md {
		t.Fatal("archive restore repaired or discarded stale metadata", err)
	}
	called := false
	if err := restoredVault.WithToken(ctx, old, func([]byte) error { called = true; return nil }); !errors.Is(err, tokencrypto.ErrTelegramTokenUnavailable) || called {
		t.Fatal("stale archived reference resolved replacement token", err)
	}
	called = false
	if err := restoredVault.WithToken(ctx, current, func(plain []byte) error {
		called = true
		if !bytes.Equal(plain, wantToken) {
			t.Error("exact current archived reference opened different synthetic data")
		}
		return nil
	}); err != nil || !called {
		t.Fatal("archived current vault data did not roundtrip", err)
	}
	if _, err := restoredStore.Loader(ctx); !errors.Is(err, ErrDeliveryMetadataUnavailable) {
		t.Fatal("restored stale loader accepted", err)
	}
	gate := &archiveIndependentGate{}
	boundary, err := NewDeliveryRestoreBoundary(gate, gate, gate)
	if err != nil {
		t.Fatal(err)
	}
	// A process-local previously authorized marker must be revoked before the
	// stale archived state is inspected. It is not an archived enabled flag.
	prior, err := boundary.Load(ctx, func(context.Context) (DeliveryRestoreMetadata, error) { return md, nil })
	if err != nil {
		t.Fatal(err)
	}
	if err := boundary.Enable(ctx, prior); err != nil || !boundary.EnabledFor(prior) || gate.probes != 1 {
		t.Fatal("synthetic prior marker not active", err)
	}
	beforeDisable := gate.disables
	rejected, err := boundary.Load(ctx, restoredStore.Loader)
	if !errors.Is(err, ErrDeliveryRestoreLoad) || rejected != (DeliveryPairVersion{}) || gate.disables != beforeDisable+1 || gate.probes != 1 || boundary.EnabledFor(prior) {
		t.Fatal("stale archive load did not revoke and fail closed", err)
	}
	if _, err := boundary.Pair(prior); !errors.Is(err, ErrActivationStale) {
		t.Fatal("old marker remained usable after refused archive load", err)
	}
	repaired := DeliveryRestoreMetadata{ChatID: md.ChatID, TokenRef: current}
	if _, err := restoredStore.Set(ctx, got.Revision, repaired); err != nil {
		t.Fatal(err)
	}
	fresh, err := boundary.Load(ctx, restoredStore.Loader)
	if err != nil || fresh == (DeliveryPairVersion{}) || fresh == prior || boundary.EnabledFor(fresh) || gate.probes != 1 {
		t.Fatal("explicit repair did not load fresh disabled state", err)
	}
	pair, err := boundary.Pair(fresh)
	if err != nil || pair.ChatID != repaired.ChatID || pair.TokenRef != current {
		t.Fatal("explicit repair loaded wrong pair", err)
	}
	final, err := restoredStore.Read(ctx)
	if err != nil || final.Revision != 2 || !final.Configured || !final.TokenCurrent || final.Metadata != repaired {
		t.Fatal("explicit repair did not advance exact metadata once", err)
	}
}
