package crypto_test

import (
	"bytes"
	"errors"
	"sync"
	"testing"

	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"
)

const postgresTelegramOne = "1000:synthetic_FIRST_Postgres_Test"
const postgresTelegramTwo = "1000:synthetic_SECOND_Postgres_Test"

func telegramPostgresStore(t *testing.T) (*panelcrypto.TelegramTokenStore, *pgxpool.Pool, *pgxpool.Pool, panelcrypto.Key) {
	t.Helper()
	app, owner, _ := keyFixture(t)
	key := kek(t)
	ring, err := panelcrypto.Open(t.Context(), app, key)
	if err != nil {
		t.Fatal(err)
	}
	store, err := panelcrypto.NewTelegramTokenStore(app, ring)
	if err != nil {
		t.Fatal(err)
	}
	return store, app, owner, key
}

func requireTelegramSQLState(t *testing.T, err error, want string) {
	t.Helper()
	var pgErr *pgconn.PgError
	if !errors.As(err, &pgErr) || pgErr.Code != want {
		t.Fatalf("expected SQLSTATE %s; got %T", want, err)
	}
}

func TestTelegramPostgresMarkerGrantsAndMonotonicProvisioning(t *testing.T) {
	app, _, _ := keyFixture(t)
	var provisioned bool
	if err := app.QueryRow(t.Context(), `SELECT provisioned FROM mimas.backup_telegram_key_state WHERE singleton`).Scan(&provisioned); err != nil || provisioned {
		t.Fatalf("initial marker: %t %v", provisioned, err)
	}
	for _, sql := range []string{
		`INSERT INTO mimas.backup_telegram_key_state VALUES (true,false) ON CONFLICT DO NOTHING`,
		`DELETE FROM mimas.backup_telegram_key_state`,
		`TRUNCATE mimas.backup_telegram_key_state`,
	} {
		_, err := app.Exec(t.Context(), sql)
		requireTelegramSQLState(t, err, "42501")
	}
	_, err := app.Exec(t.Context(), `UPDATE mimas.backup_telegram_key_state SET provisioned=true WHERE singleton`)
	requireTelegramSQLState(t, err, "23514")
	key := kek(t)
	if _, err := panelcrypto.Open(t.Context(), app, key); err != nil {
		t.Fatal(err)
	}
	if err := app.QueryRow(t.Context(), `SELECT provisioned FROM mimas.backup_telegram_key_state WHERE singleton`).Scan(&provisioned); err != nil || !provisioned {
		t.Fatalf("provisioned marker: %t %v", provisioned, err)
	}
	_, err = app.Exec(t.Context(), `UPDATE mimas.backup_telegram_key_state SET provisioned=false WHERE singleton`)
	requireTelegramSQLState(t, err, "23514")
	var n int
	if _, err := panelcrypto.Open(t.Context(), app, key); err != nil {
		t.Fatal(err)
	}
	if err := app.QueryRow(t.Context(), `SELECT count(*) FROM mimas.encryption_keys WHERE purpose='backup-telegram-token'`).Scan(&n); err != nil || n != 1 {
		t.Fatalf("repeat provisioning keys: %d %v", n, err)
	}
}

func TestTelegramPostgresVaultPersistsCiphertextAndRotatesExactReference(t *testing.T) {
	store, app, _, key := telegramPostgresStore(t)
	first, err := store.Create(t.Context(), []byte(postgresTelegramOne))
	if err != nil {
		t.Fatal(err)
	}
	if first.Revision != 1 {
		t.Fatal("initial revision")
	}
	var envelope []byte
	if err := app.QueryRow(t.Context(), `SELECT token_envelope FROM mimas.backup_telegram_tokens`).Scan(&envelope); err != nil {
		t.Fatal(err)
	}
	if bytes.Contains(envelope, []byte(postgresTelegramOne)) || len(envelope) != 44+len(postgresTelegramOne) {
		t.Fatal("unexpected persisted token representation")
	}
	if err := store.WithToken(t.Context(), first, func(b []byte) error {
		if !bytes.Equal(b, []byte(postgresTelegramOne)) {
			t.Error("initial roundtrip")
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	second, err := store.Rotate(t.Context(), first.ID, first.Revision, []byte(postgresTelegramTwo))
	if err != nil {
		t.Fatal(err)
	}
	if second.ID != first.ID || second.Revision != 2 {
		t.Fatal("exact rotation reference")
	}
	called := false
	if err := store.WithToken(t.Context(), first, func([]byte) error { called = true; return nil }); !errors.Is(err, panelcrypto.ErrTelegramTokenUnavailable) || called {
		t.Fatal("stale reference reached use")
	}
	ring, err := panelcrypto.Open(t.Context(), app, key)
	if err != nil {
		t.Fatal(err)
	}
	reopened, err := panelcrypto.NewTelegramTokenStore(app, ring)
	if err != nil {
		t.Fatal(err)
	}
	ref, err := reopened.Reference(t.Context())
	if err != nil || ref != second {
		t.Fatal("reopen reference")
	}
	if err := reopened.WithToken(t.Context(), ref, func(b []byte) error {
		if !bytes.Equal(b, []byte(postgresTelegramTwo)) {
			t.Error("rotated roundtrip")
		}
		return nil
	}); err != nil {
		t.Fatal(err)
	}
	if _, err := store.Create(t.Context(), []byte(postgresTelegramOne)); !errors.Is(err, panelcrypto.ErrTelegramTokenConflict) {
		t.Fatal("singleton insert not refused")
	}
	for _, sql := range []string{
		`UPDATE mimas.backup_telegram_tokens SET revision=0`,
		`UPDATE mimas.backup_telegram_tokens SET singleton=false`,
		`UPDATE mimas.backup_telegram_tokens SET token_envelope=decode(repeat('00',44),'hex')`,
		`UPDATE mimas.backup_telegram_tokens SET token_envelope=decode(repeat('00',301),'hex')`,
	} {
		_, err := app.Exec(t.Context(), sql)
		requireTelegramSQLState(t, err, "23514")
	}
}

func TestTelegramPostgresConcurrentCASHasOneWinner(t *testing.T) {
	store, _, _, _ := telegramPostgresStore(t)
	ref, err := store.Create(t.Context(), []byte(postgresTelegramOne))
	if err != nil {
		t.Fatal(err)
	}
	const writers = 8
	start := make(chan struct{})
	results := make(chan error, writers)
	var wg sync.WaitGroup
	for range writers {
		wg.Add(1)
		go func() {
			defer wg.Done()
			<-start
			_, err := store.Rotate(t.Context(), ref.ID, ref.Revision, []byte(postgresTelegramTwo))
			results <- err
		}()
	}
	close(start)
	wg.Wait()
	close(results)
	won, conflicts := 0, 0
	for err := range results {
		if err == nil {
			won++
		} else if errors.Is(err, panelcrypto.ErrTelegramTokenConflict) {
			conflicts++
		} else {
			t.Fatalf("unexpected CAS result: %v", err)
		}
	}
	if won != 1 || conflicts != writers-1 {
		t.Fatalf("won=%d conflicts=%d", won, conflicts)
	}
	now, err := store.Reference(t.Context())
	if err != nil || now.ID != ref.ID || now.Revision != 2 {
		t.Fatal("CAS final reference")
	}
}

func TestTelegramPostgresMissingProvisionedKeyFailsClosed(t *testing.T) {
	_, app, owner, key := telegramPostgresStore(t)
	// Simulated damaged owner-side metadata, not an application capability.
	if _, err := owner.Exec(t.Context(), `DELETE FROM mimas.encryption_keys WHERE purpose='backup-telegram-token'`); err != nil {
		t.Fatal(err)
	}
	if _, err := panelcrypto.Open(t.Context(), app, key); err == nil {
		t.Fatal("missing provisioned key recreated")
	}
	var n int
	if err := app.QueryRow(t.Context(), `SELECT count(*) FROM mimas.encryption_keys WHERE purpose='backup-telegram-token'`).Scan(&n); err != nil || n != 0 {
		t.Fatal("failure recreated key")
	}
}
