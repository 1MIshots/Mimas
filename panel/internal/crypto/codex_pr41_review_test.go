package crypto_test

import (
	"testing"

	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
)

// Review #41: adding the new HMAC purpose must not repair a lost existing
// encryption purpose by generating replacement DEKs over its ciphertext.
func TestCodexPR41MissingEncryptionPurposeDoesNotRegenerateKeys(t *testing.T) {
	app, owner, _ := keyFixture(t)
	ctx := t.Context()
	key := kek(t)
	ring, err := panelcrypto.Open(ctx, app, key)
	if err != nil {
		t.Fatal(err)
	}
	where := example(t, app)
	if err := ring.WriteSecret(ctx, where, []byte("secret-before-partial-key-loss")); err != nil {
		t.Fatal(err)
	}
	// An incomplete restore (or an owner mistake) loses one purpose,
	// leaving the KEK control and every other purpose intact.
	if _, err := owner.Exec(ctx, `DELETE FROM mimas.encryption_keys WHERE purpose='totp-seed'`); err != nil {
		t.Fatal(err)
	}
	reopened, err := panelcrypto.Open(ctx, app, key)
	if err == nil {
		_, decryptErr := reopened.Decrypt(ctx, where, stored(t, app, where.RowID))
		t.Fatalf("Open silently regenerated an existing purpose; old secret decrypt: %v", decryptErr)
	}
}
