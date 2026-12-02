package crypto_test

import (
	"testing"

	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
)

// Review of #39: the application role may DELETE the wrapped DEKs and the
// KEK control value (default privileges of migration 13 give it DML on every
// new table). Open then sees an empty keyring and silently creates new keys:
// every encrypted value already stored can never be decrypted again, and the
// panel starts as if nothing happened.
func TestReviewDeletedKeyringIsNotSilentlyRecreated(t *testing.T) {
	app, _, _ := keyFixture(t)
	ctx := t.Context()
	key := kek(t)
	ring, err := panelcrypto.Open(ctx, app, key)
	if err != nil {
		t.Fatal(err)
	}
	loc := example(t, app)
	if err := ring.WriteSecret(ctx, loc, []byte("stored-before-the-keys-vanished")); err != nil {
		t.Fatal(err)
	}
	// What an attacker with the application role (SQL injection) can do.
	if _, err := app.Exec(ctx, `DELETE FROM mimas.encryption_keys; DELETE FROM mimas.keyring_control`); err != nil {
		t.Logf("the application role cannot delete the keyring: %v", err)
		return
	}
	reopened, err := panelcrypto.Open(ctx, app, key)
	if err == nil {
		_, derr := reopened.Decrypt(ctx, loc, stored(t, app, loc.RowID))
		t.Fatalf("keyring silently recreated over existing ciphertext; old value now undecryptable: %v", derr)
	}
}
