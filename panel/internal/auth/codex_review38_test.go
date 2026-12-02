package auth

import (
	"bytes"
	"crypto/sha256"
	"errors"
	"testing"
)

// Codex review of PR #38 (2026-12-02): a name mistyped in the login field
// must not survive as plaintext in the failure bookkeeping, not only in
// audit_events. Moved here with one change: mimas.login_throttle has no
// username column any more, so the test looks for the name anywhere in the
// row (a password typed into the name field would land there).
func TestCodexUnknownLoginIsNotStoredAsPlaintext(t *testing.T) {
	pool := migratedPool(t)
	s := newTestService(t, pool, policyForWindows())
	const name = "review-mistyped-password-38"
	if _, err := s.Login(testCtx(t), name, "wrong password"); !errors.Is(err, ErrInvalidCredentials) {
		t.Fatal(err)
	}
	var rows int
	var stored bool
	if err := pool.QueryRow(testCtx(t), `SELECT count(*), coalesce(bool_or(row_to_json(t)::text LIKE '%' || $1 || '%'), false)
		FROM mimas.login_throttle t`, name).Scan(&rows, &stored); err != nil {
		t.Fatal(err)
	}
	if rows != 1 {
		t.Fatalf("%d throttle rows: the attempt must still be counted", rows)
	}
	if stored {
		t.Fatal("unknown login is stored in plaintext in mimas.login_throttle")
	}
}

// The key keeps the lock per name exactly as the name did (ADR-0017): the
// same name shares one counter, another name has its own.
func TestTheThrottleKeyKeepsOneCounterPerName(t *testing.T) {
	pool := migratedPool(t)
	s := newTestService(t, pool, policyForWindows())
	for _, name := range []string{"first-guess", "first-guess", "second-guess"} {
		if _, err := s.Login(testCtx(t), name, "wrong password"); !errors.Is(err, ErrInvalidCredentials) {
			t.Fatal(err)
		}
	}
	var rows, maxFailures, keyLength int
	if err := pool.QueryRow(testCtx(t), `SELECT count(*), max(failures), min(octet_length(name_key)) FROM mimas.login_throttle`).
		Scan(&rows, &maxFailures, &keyLength); err != nil {
		t.Fatal(err)
	}
	if rows != 2 || maxFailures != 2 || keyLength != 32 {
		t.Fatalf("%d counters, most failures %d, key length %d", rows, maxFailures, keyLength)
	}
}

// ADR-0028: the counter key is HMAC-SHA-256 under the current
// login-throttle version, not the unkeyed SHA-256 of migration 00015 (that
// one is only read, as version 0, during the switch).
func TestTheThrottleKeyIsTheHMACOfTheCurrentVersion(t *testing.T) {
	pool := migratedPool(t)
	s := newTestService(t, pool, policyForWindows())
	if _, err := s.Login(testCtx(t), "admin", "wrong password"); !errors.Is(err, ErrInvalidCredentials) {
		t.Fatal(err)
	}
	var version int64
	var key []byte
	if err := pool.QueryRow(testCtx(t), `SELECT key_version, name_key FROM mimas.login_throttle`).Scan(&version, &key); err != nil {
		t.Fatal(err)
	}
	keys, err := testRing(t, pool).LoginThrottleKeys(testCtx(t), "admin")
	if err != nil {
		t.Fatal(err)
	}
	legacy := sha256.Sum256([]byte("mimas-login-throttle-v1\nadmin"))
	if version != 1 || keys[0].Version != 1 || !bytes.Equal(key, keys[0].Key) || bytes.Equal(key, legacy[:]) {
		t.Fatalf("version %d, key %x", version, key)
	}
}
