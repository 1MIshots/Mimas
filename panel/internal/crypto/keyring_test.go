package crypto_test

import (
	"bytes"
	"context"
	"fmt"
	"log/slog"
	"path/filepath"
	"strings"
	"sync"
	"testing"

	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/schema"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

type trace struct {
	mu   sync.Mutex
	args [][]byte
	sql  []string
}

func (t *trace) TraceQueryStart(ctx context.Context, _ *pgx.Conn, d pgx.TraceQueryStartData) context.Context {
	t.mu.Lock()
	defer t.mu.Unlock()
	t.sql = append(t.sql, d.SQL)
	for _, arg := range d.Args {
		switch v := arg.(type) {
		case []byte:
			t.args = append(t.args, bytes.Clone(v))
		default:
			t.args = append(t.args, []byte(fmt.Sprint(v)))
		}
	}
	return ctx
}
func (*trace) TraceQueryEnd(context.Context, *pgx.Conn, pgx.TraceQueryEndData) {}
func kek(t *testing.T) panelcrypto.Key {
	t.Helper()
	p := filepath.Join(t.TempDir(), "kek")
	if err := panelcrypto.InitKeyFile(p); err != nil {
		t.Fatal(err)
	}
	k, err := panelcrypto.LoadKeyFile(p)
	if err != nil {
		t.Fatal(err)
	}
	return k
}
func keyFixture(t *testing.T) (*pgxpool.Pool, *pgxpool.Pool, *trace) {
	t.Helper()
	ctx := t.Context()
	d := dbtest.Fresh(t)
	if _, err := schema.Migrate(ctx, d.OwnerURL); err != nil {
		t.Fatal(err)
	}
	owner, err := db.Open(ctx, d.OwnerURL)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(owner.Close)
	cfg, err := pgxpool.ParseConfig(d.AppURL)
	if err != nil {
		t.Fatal(err)
	}
	tr := &trace{}
	cfg.ConnConfig.Tracer = tr
	app, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(app.Close)
	if _, err := owner.Exec(ctx, `CREATE TABLE mimas.secret_examples(id uuid PRIMARY KEY,seed bytea,credential bytea);
 COMMENT ON COLUMN mimas.secret_examples.id IS 'mimas:class=public';
 COMMENT ON COLUMN mimas.secret_examples.seed IS 'mimas:class=secret-encrypted;dek=totp-seed';
 COMMENT ON COLUMN mimas.secret_examples.credential IS 'mimas:class=secret-encrypted;dek=node-credential';
 CREATE TRIGGER mimas_envelope_seed BEFORE INSERT OR UPDATE ON mimas.secret_examples FOR EACH ROW EXECUTE FUNCTION mimas.check_encrypted_envelope('seed','totp-seed');
 CREATE TRIGGER mimas_envelope_credential BEFORE INSERT OR UPDATE ON mimas.secret_examples FOR EACH ROW EXECUTE FUNCTION mimas.check_encrypted_envelope('credential','node-credential');`); err != nil {
		t.Fatal(err)
	}
	return app, owner, tr
}
func example(t *testing.T, app *pgxpool.Pool) panelcrypto.Location {
	t.Helper()
	id, err := panelcrypto.NewID()
	if err != nil {
		t.Fatal(err)
	}
	if _, err = app.Exec(t.Context(), `INSERT INTO mimas.secret_examples(id) VALUES($1)`, id); err != nil {
		t.Fatal(err)
	}
	return panelcrypto.Location{Purpose: "totp-seed", Table: "mimas.secret_examples", Column: "seed", RowID: id}
}
func stored(t *testing.T, app *pgxpool.Pool, id string) []byte {
	t.Helper()
	var v []byte
	if err := app.QueryRow(t.Context(), `SELECT seed FROM mimas.secret_examples WHERE id=$1`, id).Scan(&v); err != nil {
		t.Fatal(err)
	}
	return v
}

func TestKeyringWritesCiphertextAndSurvivesBothRotations(t *testing.T) {
	var logs bytes.Buffer
	oldLogger := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, nil)))
	t.Cleanup(func() { slog.SetDefault(oldLogger) })
	app, _, tr := keyFixture(t)
	ctx := t.Context()
	old := kek(t)
	ring, err := panelcrypto.Open(ctx, app, old)
	if err != nil {
		t.Fatal(err)
	}
	for _, verb := range []string{"%v", "%#v", "%d", "%x"} {
		if fmt.Sprintf(verb, ring) != "[keyring redacted]" || fmt.Sprintf(verb, *ring) != "[keyring redacted]" {
			t.Fatalf("keyring formatter failed for %s", verb)
		}
	}
	loc := example(t, app)
	secret := []byte("unique-test-secret-marker-never-in-SQL")
	if err := ring.WriteSecret(ctx, loc, secret); err != nil {
		t.Fatal(err)
	}
	before := stored(t, app, loc.RowID)
	if bytes.Contains(before, secret) {
		t.Fatal("stored plaintext")
	}
	if _, err := panelcrypto.Open(ctx, app, kek(t)); err == nil {
		t.Fatal("foreign KEK accepted")
	}
	next := kek(t)
	if err := ring.RotateKEK(ctx, next); err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(before, stored(t, app, loc.RowID)) {
		t.Fatal("KEK rotation changed data ciphertext")
	}
	if _, err := panelcrypto.Open(ctx, app, old); err == nil {
		t.Fatal("old KEK still opens rewrapped keys")
	}
	ring, err = panelcrypto.Open(ctx, app, next)
	if err != nil {
		t.Fatal(err)
	}
	plain, err := ring.Decrypt(ctx, loc, before)
	if err != nil || !bytes.Equal(plain, secret) {
		t.Fatalf("after KEK rotation: %v", err)
	}
	if err := ring.RotateDEK(ctx, loc.Purpose); err != nil {
		t.Fatal(err)
	}
	// Old DEK remains readable until its last value is migrated.
	if _, err := ring.Decrypt(ctx, loc, before); err != nil {
		t.Fatal(err)
	}
	if moved, err := ring.Reencrypt(ctx, 1); err != nil || moved != 1 {
		t.Fatalf("batch: %d %v", moved, err)
	}
	if _, err := ring.Reencrypt(ctx, 1); err != nil {
		t.Fatal(err)
	}
	after := stored(t, app, loc.RowID)
	if bytes.Equal(before, after) {
		t.Fatal("DEK rotation did not migrate the value")
	}
	plain, err = ring.Decrypt(ctx, loc, after)
	if err != nil || !bytes.Equal(plain, secret) {
		t.Fatalf("after DEK rotation: %v", err)
	}
	if _, err := ring.Decrypt(ctx, loc, before); err == nil {
		t.Fatal("retired DEK still used")
	}
	if _, err := app.Exec(ctx, `UPDATE mimas.secret_examples SET seed=$1 WHERE id=$2`, before, loc.RowID); err == nil {
		t.Fatal("database accepted retired key")
	}
	var init, rotate, retire int
	if err := app.QueryRow(ctx, `SELECT count(*) FILTER(WHERE action='keyring.init'),count(*) FILTER(WHERE action='keyring.kek.rotate'),count(*) FILTER(WHERE action='keyring.dek.retire') FROM mimas.audit_events`).Scan(&init, &rotate, &retire); err != nil || init != 1 || rotate != 1 || retire != 1 {
		t.Fatalf("audit: %d %d %d %v", init, rotate, retire, err)
	}
	tr.mu.Lock()
	defer tr.mu.Unlock()
	for _, arg := range tr.args {
		if bytes.Contains(arg, secret) {
			t.Fatal("plaintext reached SQL parameters")
		}
	}
	for _, q := range tr.sql {
		if strings.Contains(q, string(secret)) {
			t.Fatal("plaintext reached SQL text")
		}
	}
	if strings.Contains(logs.String(), string(secret)) {
		t.Fatal("plaintext reached application logs")
	}
}

func TestDatabaseChecksEnvelopeStructureNotAuthentication(t *testing.T) {
	app, _, _ := keyFixture(t)
	ctx := t.Context()
	ring, err := panelcrypto.Open(ctx, app, kek(t))
	if err != nil {
		t.Fatal(err)
	}
	loc := example(t, app)
	valid, err := ring.Encrypt(ctx, loc, []byte("test-secret"))
	if err != nil {
		t.Fatal(err)
	}
	foreign := loc
	foreign.Purpose = "node-credential"
	foreign.Column = "credential"
	other, err := ring.Encrypt(ctx, foreign, []byte("test-secret"))
	if err != nil {
		t.Fatal(err)
	}
	unknown := bytes.Clone(valid)
	for i := range 16 {
		unknown[i] = 0
	}
	for _, bad := range [][]byte{{}, []byte("plaintext"), valid[:43], unknown, other} {
		if _, err := app.Exec(ctx, `UPDATE mimas.secret_examples SET seed=$1 WHERE id=$2`, bad, loc.RowID); err == nil {
			t.Fatal("database accepted malformed or foreign-purpose value")
		}
	}
	// A valid envelope with an invalid tag is not recognizable by PostgreSQL.
	corrupt := bytes.Clone(valid)
	corrupt[len(corrupt)-1] ^= 1
	if _, err := app.Exec(ctx, `UPDATE mimas.secret_examples SET seed=$1 WHERE id=$2`, corrupt, loc.RowID); err != nil {
		t.Fatal("structure guard pretends to validate GCM", err)
	}
	if plain, err := ring.Decrypt(ctx, loc, corrupt); err == nil || plain != nil {
		t.Fatal("application accepted bad tag")
	}
}

func TestColumnRegistryRejectsMissingWrongAndUnguardedClasses(t *testing.T) {
	app, owner, _ := keyFixture(t)
	ctx := t.Context()
	if err := schema.CheckColumnClasses(ctx, app); err != nil {
		t.Fatal(err)
	}
	cases := []struct{ bad, undo string }{
		{`COMMENT ON COLUMN mimas.users.handle IS NULL`, `COMMENT ON COLUMN mimas.users.handle IS 'mimas:class=public'`},
		{`COMMENT ON COLUMN mimas.users.handle IS 'mimas:class=unknown'`, `COMMENT ON COLUMN mimas.users.handle IS 'mimas:class=public'`},
		{`COMMENT ON COLUMN mimas.users.handle IS 'mimas:class=secret-encrypted;dek=totp-seed'`, `COMMENT ON COLUMN mimas.users.handle IS 'mimas:class=public'`},
		{`ALTER TABLE mimas.secret_examples ALTER COLUMN seed TYPE text USING encode(seed,'hex')`, `ALTER TABLE mimas.secret_examples ALTER COLUMN seed TYPE bytea USING decode(seed,'hex')`},
		{`COMMENT ON COLUMN mimas.secret_examples.seed IS 'mimas:class=secret-encrypted;dek=unknown'`, `COMMENT ON COLUMN mimas.secret_examples.seed IS 'mimas:class=secret-encrypted;dek=totp-seed'`},
		{`COMMENT ON COLUMN mimas.secret_examples.seed IS 'mimas:class=key-wrapped'`, `COMMENT ON COLUMN mimas.secret_examples.seed IS 'mimas:class=secret-encrypted;dek=totp-seed'`},
		{`ALTER TABLE mimas.secret_examples ALTER COLUMN id SET DEFAULT gen_random_uuid()`, `ALTER TABLE mimas.secret_examples ALTER COLUMN id DROP DEFAULT`},
		{`ALTER TABLE mimas.secret_examples DISABLE TRIGGER mimas_envelope_seed`, `ALTER TABLE mimas.secret_examples ENABLE TRIGGER mimas_envelope_seed`},
	}
	for _, c := range cases {
		if _, err := owner.Exec(ctx, c.bad); err != nil {
			t.Fatal(err)
		}
		if err := schema.CheckColumnClasses(ctx, app); err == nil {
			t.Fatalf("accepted: %s", c.bad)
		}
		if _, err := owner.Exec(ctx, c.undo); err != nil {
			t.Fatal(err)
		}
	}
}

func TestReencryptionResumesAfterEachBatch(t *testing.T) {
	app, _, _ := keyFixture(t)
	ctx := t.Context()
	key := kek(t)
	ring, err := panelcrypto.Open(ctx, app, key)
	if err != nil {
		t.Fatal(err)
	}
	var locations []panelcrypto.Location
	for i := 0; i < 3; i++ {
		where := example(t, app)
		locations = append(locations, where)
		if err := ring.WriteSecret(ctx, where, []byte("persistent-secret")); err != nil {
			t.Fatal(err)
		}
	}
	if err := ring.RotateDEK(ctx, "totp-seed"); err != nil {
		t.Fatal(err)
	}
	for round := 0; round < 3; round++ {
		moved, err := ring.Reencrypt(ctx, 1)
		if err != nil || moved != 1 {
			t.Fatalf("batch %d: %d %v", round, moved, err)
		}
		ring, err = panelcrypto.Open(ctx, app, key)
		if err != nil {
			t.Fatal(err)
		}
		for _, where := range locations {
			plain, err := ring.Decrypt(ctx, where, stored(t, app, where.RowID))
			if err != nil || string(plain) != "persistent-secret" {
				t.Fatalf("lost data after batch %d: %v", round, err)
			}
		}
	}
	if moved, err := ring.Reencrypt(ctx, 1); err != nil || moved != 0 {
		t.Fatalf("finished: %d %v", moved, err)
	}
}

func TestEncryptionBudgetAndCorruptBatchFailClosed(t *testing.T) {
	app, _, _ := keyFixture(t)
	ctx := t.Context()
	ring, err := panelcrypto.Open(ctx, app, kek(t))
	if err != nil {
		t.Fatal(err)
	}
	where := example(t, app)
	if err := ring.WriteSecret(ctx, where, []byte("old-secret")); err != nil {
		t.Fatal(err)
	}
	before := stored(t, app, where.RowID)
	var uses int64
	if err := app.QueryRow(ctx, `SELECT uses FROM mimas.encryption_keys WHERE purpose='totp-seed' AND write_active`).Scan(&uses); err != nil || uses != 1 {
		t.Fatalf("durable budget: %d %v", uses, err)
	}
	if _, err := app.Exec(ctx, `UPDATE mimas.encryption_keys SET uses=4294967296 WHERE purpose='totp-seed' AND write_active`); err != nil {
		t.Fatal(err)
	}
	if err := ring.WriteSecret(ctx, where, []byte("must-not-be-saved")); err == nil {
		t.Fatal("exhausted data key wrote a value")
	}
	if _, err := ring.Encrypt(ctx, where, []byte("must-not-be-returned")); err == nil {
		t.Fatal("exhausted data key encrypted a value")
	}
	if !bytes.Equal(before, stored(t, app, where.RowID)) {
		t.Fatal("exhausted write changed data")
	}
	if err := ring.RotateDEK(ctx, "totp-seed"); err != nil {
		t.Fatal(err)
	}
	if moved, err := ring.Reencrypt(ctx, 100); err != nil || moved != 1 {
		t.Fatalf("new budget: %d %v", moved, err)
	}
	// Authentication failure never partially commits a migration batch.
	bad := stored(t, app, where.RowID)
	bad[len(bad)-1] ^= 1
	if _, err := app.Exec(ctx, `UPDATE mimas.secret_examples SET seed=$1 WHERE id=$2`, bad, where.RowID); err != nil {
		t.Fatal(err)
	}
	if err := ring.RotateDEK(ctx, "totp-seed"); err != nil {
		t.Fatal(err)
	}
	if moved, err := ring.Reencrypt(ctx, 100); err == nil || moved != 0 {
		t.Fatalf("corrupt batch: %d %v", moved, err)
	}
	if !bytes.Equal(bad, stored(t, app, where.RowID)) {
		t.Fatal("corruption was silently changed")
	}
}
