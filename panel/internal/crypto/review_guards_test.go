package crypto_test

import (
	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"testing"
)

func TestKeyRegistryCannotBeDeletedByTheApplication(t *testing.T) {
	app, _, _ := keyFixture(t)
	ctx := t.Context()
	if _, err := panelcrypto.Open(ctx, app, kek(t)); err != nil {
		t.Fatal(err)
	}
	for _, table := range []string{"encryption_keys", "keyring_control"} {
		if _, err := app.Exec(ctx, "DELETE FROM mimas."+table); err == nil {
			t.Errorf("application deleted %s", table)
		}
		if _, err := app.Exec(ctx, "TRUNCATE mimas."+table); err == nil {
			t.Errorf("application truncated %s", table)
		}
	}
}

// Test initialization independently of the grants: even an accidental
// future grant or an incomplete restore must not replace a lost keyring.
func TestMissingKeyRegistryRefusesExistingCiphertext(t *testing.T) {
	app, owner, _ := keyFixture(t)
	ctx := t.Context()
	key := kek(t)
	ring, err := panelcrypto.Open(ctx, app, key)
	if err != nil {
		t.Fatal(err)
	}
	where := example(t, app)
	if err := ring.WriteSecret(ctx, where, []byte("existing-secret")); err != nil {
		t.Fatal(err)
	}
	if _, err := owner.Exec(ctx, `DELETE FROM mimas.encryption_keys; DELETE FROM mimas.keyring_control`); err != nil {
		t.Fatal(err)
	}
	if _, err := panelcrypto.Open(ctx, app, key); err == nil {
		t.Fatal("silently created replacement DEKs over ciphertext")
	}
	var count int
	if err := owner.QueryRow(ctx, `SELECT (SELECT count(*) FROM mimas.encryption_keys)+(SELECT count(*) FROM mimas.keyring_control)`).Scan(&count); err != nil || count != 0 {
		t.Fatalf("failed initialization wrote keys: %d %v", count, err)
	}
}

func TestEmptySecretFieldsStillAllowFirstInitialization(t *testing.T) {
	app, _, _ := keyFixture(t)
	_ = example(t, app) // an existing row, but no secret value yet
	if _, err := panelcrypto.Open(t.Context(), app, kek(t)); err != nil {
		t.Fatal(err)
	}
}
