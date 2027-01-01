package schema

import (
	"errors"
	"path/filepath"
	"reflect"
	"testing"

	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/jackc/pgx/v5/pgconn"
)

func TestDeliveryMetadataIndependentUpgrade35PreservesDataAndNoDestination(t *testing.T) {
	d := dbtest.Fresh(t)
	if err := upToForTests(ctx(t), d.OwnerURL, 35); err != nil {
		t.Fatal(err)
	}
	owner := openAs(t, d.OwnerURL)
	app := openAs(t, d.AppURL)
	if _, err := owner.Exec(ctx(t), `INSERT INTO mimas.users(handle) VALUES ('metadata36-preserved')`); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(t.TempDir(), "synthetic-kek")
	if err := panelcrypto.InitKeyFile(path); err != nil {
		t.Fatal(err)
	}
	key, err := panelcrypto.LoadKeyFile(path)
	if err != nil {
		t.Fatal(err)
	}
	ring, err := panelcrypto.Open(ctx(t), app, key)
	if err != nil {
		t.Fatal(err)
	}
	vault, err := panelcrypto.NewTelegramTokenStore(app, ring)
	if err != nil {
		t.Fatal(err)
	}
	before, err := vault.Create(ctx(t), []byte("2601:synthetic_UPGRADE_PRESERVED"))
	if err != nil {
		t.Fatal(err)
	}
	versions, err := Migrate(ctx(t), d.OwnerURL)
	if err != nil || !reflect.DeepEqual(versions, []int64{36}) {
		t.Fatalf("upgrade result %v: %v", versions, err)
	}
	after, err := vault.Reference(ctx(t))
	if err != nil || after != before {
		t.Fatal("migration changed exact credential ref", err)
	}
	used := false
	if err := vault.WithToken(ctx(t), before, func(token []byte) error { used = string(token) == "2601:synthetic_UPGRADE_PRESERVED"; return nil }); err != nil || !used {
		t.Fatal("migration changed ciphertext", err)
	}
	var rows, empty, kept int
	if err := app.QueryRow(ctx(t), `SELECT
  (SELECT count(*) FROM mimas.backup_telegram_metadata),
  (SELECT count(*) FROM mimas.backup_telegram_metadata WHERE singleton AND revision=0 AND chat_id IS NULL AND token_id IS NULL AND token_revision IS NULL),
  (SELECT count(*) FROM mimas.users WHERE handle='metadata36-preserved')`).Scan(&rows, &empty, &kept); err != nil || rows != 1 || empty != 1 || kept != 1 {
		t.Fatal("upgrade seeded destination or lost data", err)
	}
	var columns []string
	rs, err := app.Query(ctx(t), `SELECT attname FROM pg_attribute WHERE attrelid='mimas.backup_telegram_metadata'::regclass AND attnum>0 AND NOT attisdropped ORDER BY attnum`)
	if err != nil {
		t.Fatal(err)
	}
	for rs.Next() {
		var c string
		if err := rs.Scan(&c); err != nil {
			t.Fatal(err)
		}
		columns = append(columns, c)
	}
	rs.Close()
	if err := rs.Err(); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(columns, []string{"singleton", "revision", "chat_id", "token_id", "token_revision"}) {
		t.Fatalf("metadata includes unexpected persisted fields: %v", columns)
	}
	if err := CheckVersion(ctx(t), app); err != nil {
		t.Fatal(err)
	}
	if again, err := Migrate(ctx(t), d.OwnerURL); err != nil || len(again) != 0 {
		t.Fatal("migration not idempotent", err)
	}
	if err := CheckApplicationRole(ctx(t), app); err != nil {
		t.Fatal("ordinary application role rejected", err)
	}
}

func TestDeliveryMetadataIndependentSQLGuardsAndPermissions(t *testing.T) {
	d := dbtest.Fresh(t)
	if _, err := Migrate(ctx(t), d.OwnerURL); err != nil {
		t.Fatal(err)
	}
	app := openAs(t, d.AppURL)
	for _, q := range []string{
		`DELETE FROM mimas.backup_telegram_metadata`,
		`TRUNCATE mimas.backup_telegram_metadata`,
		`INSERT INTO mimas.backup_telegram_metadata(singleton,revision) VALUES(true,0) ON CONFLICT DO NOTHING`,
	} {
		_, err := app.Exec(ctx(t), q)
		var pgErr *pgconn.PgError
		if !errors.As(err, &pgErr) || pgErr.Code != "42501" {
			t.Fatalf("unexpected metadata permission result: %T %v", err, err)
		}
	}
	for name, q := range map[string]string{
		"unchanged revision":     `UPDATE mimas.backup_telegram_metadata SET revision=0`,
		"revision skip":          `UPDATE mimas.backup_telegram_metadata SET revision=2`,
		"negative revision":      `UPDATE mimas.backup_telegram_metadata SET revision=-1`,
		"nonpositive chat":       `UPDATE mimas.backup_telegram_metadata SET revision=1,chat_id=0,token_id='00000000-0000-4000-8000-000000000001',token_revision=1`,
		"chat only":              `UPDATE mimas.backup_telegram_metadata SET revision=1,chat_id=1`,
		"ref only":               `UPDATE mimas.backup_telegram_metadata SET revision=1,token_id='00000000-0000-4000-8000-000000000001',token_revision=1`,
		"missing token revision": `UPDATE mimas.backup_telegram_metadata SET revision=1,chat_id=1,token_id='00000000-0000-4000-8000-000000000001'`,
		"zero token revision":    `UPDATE mimas.backup_telegram_metadata SET revision=1,chat_id=1,token_id='00000000-0000-4000-8000-000000000001',token_revision=0`,
	} {
		t.Run(name, func(t *testing.T) {
			_, err := app.Exec(ctx(t), q)
			var pgErr *pgconn.PgError
			if !errors.As(err, &pgErr) || pgErr.Code != "23514" {
				t.Fatalf("invalid tuple not rejected by check: %T %v", err, err)
			}
		})
	}
	var revision int64
	if err := app.QueryRow(ctx(t), `SELECT revision FROM mimas.backup_telegram_metadata WHERE singleton`).Scan(&revision); err != nil || revision != 0 {
		t.Fatal("rejected writes changed control row", err)
	}
	// A legitimate CAS clear remains permitted and increments, not resets.
	if _, err := app.Exec(ctx(t), `UPDATE mimas.backup_telegram_metadata SET revision=1 WHERE singleton AND revision=0`); err != nil {
		t.Fatal("application cannot update control row", err)
	}
}

func TestDeliveryMetadataIndependentRoleCheckRejectsRecreationGrant(t *testing.T) {
	d := dbtest.Fresh(t)
	if _, err := Migrate(ctx(t), d.OwnerURL); err != nil {
		t.Fatal(err)
	}
	owner := openAs(t, d.OwnerURL)
	app := openAs(t, d.AppURL)
	if err := CheckApplicationRole(ctx(t), app); err != nil {
		t.Fatal("ordinary application role rejected", err)
	}
	if _, err := owner.Exec(ctx(t), `GRANT INSERT ON mimas.backup_telegram_metadata TO `+ident(d.AppRole)); err != nil {
		t.Fatal(err)
	}
	if err := CheckApplicationRole(ctx(t), app); !errors.Is(err, ErrRole) {
		t.Fatal("serve accepted accidental metadata recreation grant", err)
	}
	if _, err := owner.Exec(ctx(t), `REVOKE INSERT ON mimas.backup_telegram_metadata FROM `+ident(d.AppRole)); err != nil {
		t.Fatal(err)
	}
	if err := CheckApplicationRole(ctx(t), app); err != nil {
		t.Fatal("ordinary role did not recover after revoke", err)
	}
}
