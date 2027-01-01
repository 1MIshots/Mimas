package schema

import (
	"testing"

	"github.com/1mishots/mimas/panel/internal/dbtest"
)

// The upgrade is additive: it must not seed a destination, token or active
// purpose, or discard pre-existing installation data. No delivery is started.
func TestTelegramMigration35UpgradesWithoutSeedingCredentials(t *testing.T) {
	d := dbtest.Fresh(t)
	if err := upToForTests(ctx(t), d.OwnerURL, 34); err != nil {
		t.Fatal(err)
	}
	owner := openAs(t, d.OwnerURL)
	if _, err := owner.Exec(ctx(t), `INSERT INTO mimas.users (handle) VALUES ('migration35-kept')`); err != nil {
		t.Fatal(err)
	}
	applied, err := Migrate(ctx(t), d.OwnerURL)
	if err != nil || len(applied) != 2 || applied[0] != 35 || applied[1] != 36 {
		t.Fatalf("migration result: %v, %v", applied, err)
	}
	var kept, tokens, keys, markers int
	var provisioned bool
	if err := owner.QueryRow(ctx(t), `SELECT
 (SELECT count(*) FROM mimas.users WHERE handle='migration35-kept'),
 (SELECT count(*) FROM mimas.backup_telegram_tokens),
 (SELECT count(*) FROM mimas.encryption_keys WHERE purpose='backup-telegram-token'),
 (SELECT count(*) FROM mimas.backup_telegram_key_state),
 (SELECT provisioned FROM mimas.backup_telegram_key_state WHERE singleton)`).Scan(&kept, &tokens, &keys, &markers, &provisioned); err != nil {
		t.Fatal(err)
	}
	if kept != 1 || tokens != 0 || keys != 0 || markers != 1 || provisioned {
		t.Fatalf("unexpected migrated state: kept=%d token=%d key=%d marker=%d provisioned=%t", kept, tokens, keys, markers, provisioned)
	}
	if err := CheckVersion(ctx(t), owner); err != nil {
		t.Fatal(err)
	}
	if again, err := Migrate(ctx(t), d.OwnerURL); err != nil || len(again) != 0 {
		t.Fatalf("repeat migration: %v %v", again, err)
	}
	if err := CheckApplicationRole(ctx(t), openAs(t, d.AppURL)); err != nil {
		t.Fatalf("application grants: %v", err)
	}
}
