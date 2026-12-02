package crypto_test

import (
	"bytes"
	"context"
	"crypto/sha256"
	"errors"
	"fmt"
	"testing"
	"time"

	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"github.com/1mishots/mimas/panel/internal/schema"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"
)

// ADR-0028: login counters are keyed by HMAC-SHA-256 under a separate,
// versioned key `login-throttle`; at most two versions act at once, and only
// the counters' maintenance retires an old one after the transition window.

// backdate moves the creation time of a login-throttle key version into
// the past. The database forbids this to everybody but a test that, as the
// owner, switches the guard off for one statement.
func backdate(t *testing.T, owner *pgxpool.Pool, version int64, age time.Duration) {
	t.Helper()
	err := pgx.BeginFunc(t.Context(), owner, func(tx pgx.Tx) error {
		if _, err := tx.Exec(t.Context(), `ALTER TABLE mimas.encryption_keys DISABLE TRIGGER encryption_keys_login_throttle`); err != nil {
			return err
		}
		tag, err := tx.Exec(t.Context(), `UPDATE mimas.encryption_keys SET created_at = now() - $1::interval
			WHERE purpose = 'login-throttle' AND version = $2`, fmt.Sprintf("%d seconds", int64(age.Seconds())), version)
		if err != nil {
			return err
		}
		if tag.RowsAffected() != 1 {
			return errors.New("no such login-throttle version")
		}
		_, err = tx.Exec(t.Context(), `ALTER TABLE mimas.encryption_keys ENABLE TRIGGER encryption_keys_login_throttle`)
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
}

// oldCounter writes a counter under a version that is not the current one,
// as a panel did before the switch; the database refuses this to the
// application, so the owner switches the guard off for one statement.
func oldCounter(t *testing.T, owner *pgxpool.Pool, version int64, key []byte) {
	t.Helper()
	err := pgx.BeginFunc(t.Context(), owner, func(tx pgx.Tx) error {
		if _, err := tx.Exec(t.Context(), `ALTER TABLE mimas.login_throttle DISABLE TRIGGER login_throttle_current_version`); err != nil {
			return err
		}
		if _, err := tx.Exec(t.Context(), `INSERT INTO mimas.login_throttle (key_version, name_key, failures, window_started_at, last_failure_at)
			VALUES ($1, $2, 1, now(), now())`, version, key); err != nil {
			return err
		}
		_, err := tx.Exec(t.Context(), `ALTER TABLE mimas.login_throttle ENABLE TRIGGER login_throttle_current_version`)
		return err
	})
	if err != nil {
		t.Fatal(err)
	}
}

func throttleKeys(t *testing.T, ring *panelcrypto.Ring, name string) []panelcrypto.ThrottleKey {
	t.Helper()
	keys, err := ring.LoginThrottleKeys(t.Context(), name)
	if err != nil {
		t.Fatal(err)
	}
	return keys
}

func versions(keys []panelcrypto.ThrottleKey) []int64 {
	var out []int64
	for _, k := range keys {
		out = append(out, k.Version)
	}
	return out
}

func sameVersions(keys []panelcrypto.ThrottleKey, want ...int64) bool {
	got := versions(keys)
	if len(got) != len(want) {
		return false
	}
	for i := range want {
		if got[i] != want[i] {
			return false
		}
	}
	return true
}

func scalar[T any](t *testing.T, pool *pgxpool.Pool, query string, args ...any) T {
	t.Helper()
	var v T
	if err := pool.QueryRow(t.Context(), query, args...).Scan(&v); err != nil {
		t.Fatal(err)
	}
	return v
}

// retireLegacy ends the SHA-256 version 0 the way the maintenance does it
// after the window.
func retireLegacy(t *testing.T, ring *panelcrypto.Ring, owner *pgxpool.Pool) {
	t.Helper()
	backdate(t, owner, 1, panelcrypto.ThrottleTransition+time.Minute)
	if n, err := ring.RetireLoginThrottle(t.Context()); err != nil || n != 1 {
		t.Fatalf("retire version 0: %d %v", n, err)
	}
}

func TestThrottleKeysAreHMACUnderTheirOwnKeyAndSurviveKEKRotation(t *testing.T) {
	app, _, _ := keyFixture(t)
	ctx := t.Context()
	first := kek(t)
	ring, err := panelcrypto.Open(ctx, app, first)
	if err != nil {
		t.Fatal(err)
	}
	keys := throttleKeys(t, ring, "admin")
	legacy := sha256.Sum256([]byte("mimas-login-throttle-v1\nadmin"))
	if !sameVersions(keys, 1, 0) || len(keys[0].Key) != 32 || !bytes.Equal(keys[1].Key, legacy[:]) || bytes.Equal(keys[0].Key, legacy[:]) {
		t.Fatalf("keys %v", versions(keys))
	}
	if again := throttleKeys(t, ring, "admin"); !bytes.Equal(again[0].Key, keys[0].Key) {
		t.Fatal("the counter key of a name is not stable")
	}
	if other := throttleKeys(t, ring, "admin2"); bytes.Equal(other[0].Key, keys[0].Key) {
		t.Fatal("two names share a counter key")
	}
	next := kek(t)
	if err := ring.RotateKEK(ctx, next); err != nil {
		t.Fatal(err)
	}
	rotated, err := panelcrypto.Open(ctx, app, next)
	if err != nil {
		t.Fatal(err)
	}
	if after := throttleKeys(t, rotated, "admin"); !sameVersions(after, 1, 0) || !bytes.Equal(after[0].Key, keys[0].Key) {
		t.Fatal("rotating the KEK changed the counter keys")
	}
}

func TestTheLoginThrottleKeyNeverEncrypts(t *testing.T) {
	app, owner, _ := keyFixture(t)
	ring, err := panelcrypto.Open(t.Context(), app, kek(t))
	if err != nil {
		t.Fatal(err)
	}
	where := example(t, app)
	where.Purpose = "login-throttle"
	if _, err := ring.Encrypt(t.Context(), where, []byte("secret")); err == nil {
		t.Fatal("encrypted under the login-throttle key")
	}
	if err := ring.WriteSecret(t.Context(), where, []byte("secret")); err == nil {
		t.Fatal("wrote a secret under the login-throttle key")
	}
	if _, err := owner.Exec(t.Context(), `COMMENT ON COLUMN mimas.secret_examples.seed IS 'mimas:class=secret-encrypted;dek=login-throttle'`); err != nil {
		t.Fatal(err)
	}
	if err := schema.CheckColumnClasses(t.Context(), app); err == nil {
		t.Fatal("a column encrypted under the login-throttle key accepted")
	}
}

// Clarification 2: background reencryption and ordinary DEK retirement
// never retire the login-throttle key, though no ciphertext refers to it.
func TestReencryptionNeverRetiresTheLoginThrottleKey(t *testing.T) {
	app, owner, _ := keyFixture(t)
	ctx := t.Context()
	ring, err := panelcrypto.Open(ctx, app, kek(t))
	if err != nil {
		t.Fatal(err)
	}
	retireLegacy(t, ring, owner)
	if err := ring.RotateDEK(ctx, "login-throttle"); err != nil {
		t.Fatal(err)
	}
	backdate(t, owner, 2, panelcrypto.ThrottleTransition+time.Hour) // even long after the window
	for range 3 {
		if _, err := ring.Reencrypt(ctx, 100); err != nil {
			t.Fatalf("reencryption: %v", err)
		}
	}
	if retired := scalar[bool](t, owner, `SELECT retired_at IS NOT NULL FROM mimas.encryption_keys WHERE purpose = 'login-throttle' AND version = 1`); retired {
		t.Fatal("reencryption retired the login-throttle key")
	}
	if keys := throttleKeys(t, ring, "admin"); !sameVersions(keys, 2, 1) {
		t.Fatalf("versions %v", versions(keys))
	}
	if n := scalar[int](t, owner, `SELECT count(*) FROM mimas.audit_events WHERE action = 'keyring.dek.retire' AND details->>'purpose' = 'login-throttle'`); n != 0 {
		t.Fatal("reencryption recorded a login-throttle retirement")
	}
}

// Even if the code tried, the database refuses an early retirement.
func TestTheDatabaseRefusesEarlyRetirement(t *testing.T) {
	app, owner, _ := keyFixture(t)
	ctx := t.Context()
	ring, err := panelcrypto.Open(ctx, app, kek(t))
	if err != nil {
		t.Fatal(err)
	}
	legacy := `UPDATE mimas.login_throttle_legacy SET retired_at = now()`
	if _, err := app.Exec(ctx, legacy); err == nil {
		t.Fatal("version 0 retired before the window")
	}
	backdate(t, owner, 1, panelcrypto.ThrottleTransition-time.Minute)
	if n, err := ring.RetireLoginThrottle(ctx); err != nil || n != 0 {
		t.Fatalf("maintenance retired version 0 a minute early: %d %v", n, err)
	}
	if _, err := app.Exec(ctx, legacy); err == nil {
		t.Fatal("version 0 retired a minute before the window")
	}
	oldCounter(t, owner, 0, bytes.Repeat([]byte{7}, 32))
	backdate(t, owner, 1, panelcrypto.ThrottleTransition+time.Minute)
	if _, err := app.Exec(ctx, legacy); err == nil {
		t.Fatal("version 0 retired while its counters remain")
	}
	if n, err := ring.RetireLoginThrottle(ctx); err != nil || n != 1 {
		t.Fatalf("version 0 not retired after the window: %d %v", n, err)
	}
	if left := scalar[int](t, owner, `SELECT count(*) FROM mimas.login_throttle WHERE key_version = 0`); left != 0 {
		t.Fatalf("%d SHA-256 counters left beside HMAC", left)
	}
	if _, err := app.Exec(ctx, `UPDATE mimas.login_throttle_legacy SET retired_at = NULL`); err == nil {
		t.Fatal("version 0 came back")
	}
	if keys := throttleKeys(t, ring, "admin"); !sameVersions(keys, 1) {
		t.Fatalf("version 0 still searched: %v", versions(keys))
	}
	if n := scalar[int](t, owner, `SELECT count(*) FROM mimas.audit_events WHERE action = 'login_throttle.legacy.retire'`); n != 1 {
		t.Fatalf("%d retirement records of version 0", n)
	}

	if err := ring.RotateDEK(ctx, "login-throttle"); err != nil {
		t.Fatal(err)
	}
	retireV1 := `UPDATE mimas.encryption_keys SET retired_at = now() WHERE purpose = 'login-throttle' AND version = 1`
	if _, err := app.Exec(ctx, retireV1); err == nil {
		t.Fatal("version 1 retired right after the rotation")
	}
	oldCounter(t, owner, 1, bytes.Repeat([]byte{8}, 32))
	backdate(t, owner, 2, panelcrypto.ThrottleTransition-time.Minute)
	if n, err := ring.RetireLoginThrottle(ctx); err != nil || n != 0 {
		t.Fatalf("maintenance retired version 1 a minute early: %d %v", n, err)
	}
	backdate(t, owner, 2, panelcrypto.ThrottleTransition+time.Minute)
	if _, err := app.Exec(ctx, retireV1); err == nil {
		t.Fatal("version 1 retired while its counters remain")
	}
	if _, err := app.Exec(ctx, `UPDATE mimas.encryption_keys SET created_at = created_at - interval '2 days' WHERE purpose = 'login-throttle'`); err == nil {
		t.Fatal("the application moved a key's creation time")
	}
	if n, err := ring.RetireLoginThrottle(ctx); err != nil || n != 1 {
		t.Fatalf("version 1 not retired after the window: %d %v", n, err)
	}
	if left := scalar[int](t, owner, `SELECT count(*) FROM mimas.login_throttle WHERE key_version = 1`); left != 0 {
		t.Fatalf("%d counters of the retired version left", left)
	}
	if keys := throttleKeys(t, ring, "admin"); !sameVersions(keys, 2) {
		t.Fatalf("versions %v", versions(keys))
	}
	if _, err := app.Exec(ctx, `UPDATE mimas.encryption_keys SET retired_at = NULL WHERE purpose = 'login-throttle' AND version = 1`); err == nil {
		t.Fatal("a retired version came back")
	}
}

// At most two versions: the code refuses a rotation while the previous
// version (version 0 included) is not retired, and so does the database.
func TestAThirdVersionIsRefused(t *testing.T) {
	app, owner, _ := keyFixture(t)
	ctx := t.Context()
	ring, err := panelcrypto.Open(ctx, app, kek(t))
	if err != nil {
		t.Fatal(err)
	}
	// Without a version being retired, only the guard (not the index of
	// retired versions) stops a new non-writing version.
	if _, err := app.Exec(ctx, `INSERT INTO mimas.encryption_keys (key_id, purpose, version, wrapped, write_active)
		VALUES (gen_random_uuid(), 'login-throttle', 9, decode(repeat('00', 60), 'hex'), false)`); err == nil {
		t.Fatal("the database accepted a non-writing new version")
	}
	if err := ring.RotateDEK(ctx, "login-throttle"); !errors.Is(err, panelcrypto.ErrThrottleTransition) {
		t.Fatalf("rotated while version 0 is active: %v", err)
	}
	deactivate := func(version int64) error {
		_, err := app.Exec(ctx, `UPDATE mimas.encryption_keys SET write_active = false WHERE purpose = 'login-throttle' AND version = $1`, version)
		return err
	}
	if err := deactivate(1); err == nil {
		t.Fatal("the database let the current version go while version 0 is active")
	}
	retireLegacy(t, ring, owner)
	if err := ring.RotateDEK(ctx, "login-throttle"); err != nil {
		t.Fatal(err)
	}
	if err := ring.RotateDEK(ctx, "login-throttle"); !errors.Is(err, panelcrypto.ErrThrottleTransition) {
		t.Fatalf("a third version: %v", err)
	}
	if err := deactivate(2); err == nil {
		t.Fatal("the database let two versions be retired at once")
	}
	if n := scalar[int](t, owner, `SELECT count(*) FROM mimas.encryption_keys WHERE purpose = 'login-throttle' AND retired_at IS NULL`); n != 2 {
		t.Fatalf("%d active login-throttle versions", n)
	}
	backdate(t, owner, 2, panelcrypto.ThrottleTransition+time.Minute)
	if n, err := ring.RetireLoginThrottle(ctx); err != nil || n != 1 {
		t.Fatalf("retire version 1: %d %v", n, err)
	}
	if err := ring.RotateDEK(ctx, "login-throttle"); err != nil {
		t.Fatalf("rotation after the previous version retired: %v", err)
	}
	if keys := throttleKeys(t, ring, "admin"); !sameVersions(keys, 3, 2) {
		t.Fatalf("versions %v", versions(keys))
	}
}

// Writes go only to the current version; a writer holds the key row, so a
// rotation waits for it, and a writer with keys from before the rotation is
// told to retry.
func TestOnlyTheCurrentVersionIsWritten(t *testing.T) {
	app, owner, _ := keyFixture(t)
	ctx := t.Context()
	ring, err := panelcrypto.Open(ctx, app, kek(t))
	if err != nil {
		t.Fatal(err)
	}
	for _, version := range []int64{0, 2} {
		if _, err := app.Exec(ctx, `INSERT INTO mimas.login_throttle (key_version, name_key, failures, window_started_at, last_failure_at)
			VALUES ($1, $2, 1, now(), now())`, version, bytes.Repeat([]byte{9}, 32)); err == nil {
			t.Fatalf("wrote a counter under version %d", version)
		}
	}
	retireLegacy(t, ring, owner)
	tx, err := app.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = tx.Rollback(ctx) }()
	if _, err := tx.Exec(ctx, `INSERT INTO mimas.login_throttle (key_version, name_key, failures, window_started_at, last_failure_at)
		VALUES (1, $1, 1, now(), now())`, bytes.Repeat([]byte{1}, 32)); err != nil {
		t.Fatal(err)
	}
	rotated := make(chan error, 1)
	go func() { rotated <- ring.RotateDEK(context.Background(), "login-throttle") }()
	select {
	case err := <-rotated:
		t.Fatalf("the rotation did not wait for a running attempt: %v", err)
	case <-time.After(500 * time.Millisecond):
	}
	if err := tx.Commit(ctx); err != nil {
		t.Fatal(err)
	}
	if err := <-rotated; err != nil {
		t.Fatal(err)
	}
	_, err = app.Exec(ctx, `INSERT INTO mimas.login_throttle (key_version, name_key, failures, window_started_at, last_failure_at)
		VALUES (1, $1, 1, now(), now())`, bytes.Repeat([]byte{2}, 32))
	var pgErr *pgconn.PgError
	if !errors.As(err, &pgErr) || pgErr.Code != "40001" {
		t.Fatalf("a write with keys from before the rotation: %v", err)
	}
}

// Review of #41: once version 0 was retired, the login-throttle key surely
// existed, so its loss is damage to restore, not a key to add.
func TestALostLoginThrottleKeyIsNotRecreatedAfterTheSwitch(t *testing.T) {
	app, owner, _ := keyFixture(t)
	ctx := t.Context()
	key := kek(t)
	ring, err := panelcrypto.Open(ctx, app, key)
	if err != nil {
		t.Fatal(err)
	}
	retireLegacy(t, ring, owner)
	if _, err := owner.Exec(ctx, `DELETE FROM mimas.encryption_keys WHERE purpose = 'login-throttle'`); err != nil {
		t.Fatal(err)
	}
	if _, err := panelcrypto.Open(ctx, app, key); err == nil {
		t.Fatal("a lost login-throttle key was silently recreated")
	}
}

// An existing registry from before migration 19 gets the key at the next
// start; counters that refer to a missing key stop the start instead.
func TestOpenAddsTheLoginThrottleKeyOnlyWhenNoCounterNeedsAnOldOne(t *testing.T) {
	app, owner, _ := keyFixture(t)
	ctx := t.Context()
	key := kek(t)
	if _, err := panelcrypto.Open(ctx, app, key); err != nil {
		t.Fatal(err)
	}
	if _, err := owner.Exec(ctx, `DELETE FROM mimas.encryption_keys WHERE purpose = 'login-throttle'`); err != nil {
		t.Fatal(err)
	}
	ring, err := panelcrypto.Open(ctx, app, key)
	if err != nil {
		t.Fatalf("an upgraded registry did not get the key: %v", err)
	}
	if keys := throttleKeys(t, ring, "admin"); !sameVersions(keys, 1, 0) {
		t.Fatalf("versions %v", versions(keys))
	}
	if n := scalar[int](t, owner, `SELECT count(*) FROM mimas.audit_events WHERE action = 'keyring.purpose.add' AND details->>'purpose' = 'login-throttle'`); n != 1 {
		t.Fatalf("%d records of the added key", n)
	}
	if _, err := app.Exec(ctx, `INSERT INTO mimas.login_throttle (key_version, name_key, failures, window_started_at, last_failure_at)
		VALUES (1, $1, 1, now(), now())`, bytes.Repeat([]byte{3}, 32)); err != nil {
		t.Fatal(err)
	}
	if _, err := owner.Exec(ctx, `DELETE FROM mimas.encryption_keys WHERE purpose = 'login-throttle'`); err != nil {
		t.Fatal(err)
	}
	if _, err := panelcrypto.Open(ctx, app, key); err == nil {
		t.Fatal("a new key replaced the one the counters refer to")
	}
}
