package backup

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"testing"
	"time"

	"filippo.io/age"
	"github.com/1mishots/mimas/panel/internal/commands"
	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/pki"
	"github.com/1mishots/mimas/panel/internal/recovery"
	"github.com/1mishots/mimas/panel/internal/schema"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

type restoreSource struct {
	d          dbtest.Database
	owner      *pgxpool.Pool
	result     Result
	ciphertext []byte
	identity   *age.X25519Identity
	recipients []string
	restoreID  string // the source panel's restore_id when the copy was made
}

// restoreFixture makes a real backup of a panel with a node, a rotated KEK,
// a node CA and a recovery mark left from an earlier restore.
func restoreFixture(t *testing.T) restoreSource {
	t.Helper()
	dump := postgresDumpForTest(t)
	d, owner, app, original := snapshotFixture(t)
	root := t.TempDir()
	kekPath := filepath.Join(root, "kek")
	if err := panelcrypto.InitKeyFile(kekPath); err != nil {
		t.Fatal(err)
	}
	key, err := panelcrypto.LoadKeyFile(kekPath)
	if err != nil {
		t.Fatal(err)
	}
	ring, err := panelcrypto.Open(t.Context(), app, original)
	if err != nil {
		t.Fatal(err)
	}
	if err := ring.RotateKEK(t.Context(), key); err != nil {
		t.Fatal(err)
	}
	ca, err := pki.Generate(time.Now())
	if err != nil {
		t.Fatal(err)
	}
	keyPath, certPath := filepath.Join(root, "ca-key"), filepath.Join(root, "ca-cert")
	if err := ca.WriteFiles(keyPath, certPath); err != nil {
		t.Fatal(err)
	}
	var nodeID string
	if err := owner.QueryRow(t.Context(), `INSERT INTO mimas.nodes(name) VALUES('restore-node') RETURNING id`).Scan(&nodeID); err != nil {
		t.Fatal(err)
	}
	// In the copy: one command applied, one delivered, one still queued.
	queue := commands.New(app)
	if err := queue.SetKinds(t.Context(), nodeID, []string{commands.KindPing}); err != nil {
		t.Fatal(err)
	}
	for i := 1; i <= 3; i++ {
		c, err := queue.Enqueue(t.Context(), nodeID, commands.KindPing, json.RawMessage(`{}`), time.Hour)
		if err != nil {
			t.Fatal(err)
		}
		if i < 3 {
			if _, _, err := queue.Poll(t.Context(), nodeID); err != nil {
				t.Fatal(err)
			}
		}
		if i == 1 {
			if err := queue.Ack(t.Context(), nodeID, commands.Ack{CommandID: c.ID, Seq: c.Seq, State: commands.StateApplied}); err != nil {
				t.Fatal(err)
			}
		}
	}
	if _, err := owner.Exec(t.Context(), `INSERT INTO mimas.recovery_mode(restore_id, backup_sha256, backup_created_at) VALUES ('00000000-0000-4000-8000-000000000001', repeat('a', 64), now())`); err != nil {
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
	recipients := []string{first.Recipient().String(), second.Recipient().String()}
	dir := t.TempDir()
	if err := os.Chmod(dir, 0700); err != nil {
		t.Fatal(err)
	}
	result, err := Create(t.Context(), owner, d.OwnerURL, Options{
		Recipients: recipients, Directory: dir, TempDir: t.TempDir(),
		KEKFile: kekPath, CAKeyFile: keyPath, CACertFile: certPath,
		PGDump: dump, PanelVersion: "restore-test",
	})
	if err != nil {
		t.Fatal(err)
	}
	ciphertext, err := os.ReadFile(result.Path)
	if err != nil {
		t.Fatal(err)
	}
	var restoreID string
	if err := owner.QueryRow(t.Context(), `SELECT restore_id::text FROM mimas.installation`).Scan(&restoreID); err != nil {
		t.Fatal(err)
	}
	return restoreSource{d: d, owner: owner, result: result, ciphertext: ciphertext, identity: first, recipients: recipients, restoreID: restoreID}
}

// emptyTarget creates an empty database for the source's owner role, as a
// clean host has it before restore.
func emptyTarget(t *testing.T, d dbtest.Database, suffix string) (ownerURL, appURL string, pool *pgxpool.Pool) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	admin, err := pgx.Connect(ctx, dbtest.AdminURL(t))
	if err != nil {
		t.Fatal(err)
	}
	defer admin.Close(ctx)
	name := d.Name + "_" + suffix
	quoted, owner := pgx.Identifier{name}.Sanitize(), pgx.Identifier{d.OwnerRole}.Sanitize()
	for _, sql := range []string{"CREATE DATABASE " + quoted, "GRANT CREATE ON DATABASE " + quoted + " TO " + owner} {
		if _, err := admin.Exec(ctx, sql); err != nil {
			t.Fatal(err)
		}
	}
	t.Cleanup(func() {
		// DROP DATABASE forces a checkpoint; under WSL2 its fsync once took 36 s.
		ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
		defer cancel()
		conn, err := pgx.Connect(ctx, dbtest.AdminURL(t))
		if err != nil {
			t.Errorf("drop restore target: %v", err)
			return
		}
		defer conn.Close(ctx)
		if _, err := conn.Exec(ctx, "DROP DATABASE IF EXISTS "+quoted+" WITH (FORCE)"); err != nil {
			t.Errorf("drop restore target: %v", err)
		}
	})
	inDB, err := pgx.Connect(ctx, dbtest.InDatabase(t, name))
	if err != nil {
		t.Fatal(err)
	}
	defer inDB.Close(ctx)
	if _, err := inDB.Exec(ctx, "GRANT CREATE ON SCHEMA public TO "+owner); err != nil {
		t.Fatal(err)
	}
	ownerURL, appURL = withDatabase(t, d.OwnerURL, name), withDatabase(t, d.AppURL, name)
	pool, err = db.Open(ctx, ownerURL)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(pool.Close)
	return ownerURL, appURL, pool
}

func withDatabase(t *testing.T, raw, name string) string {
	t.Helper()
	u, err := url.Parse(raw)
	if err != nil {
		t.Fatal(err)
	}
	u.Path = "/" + name
	return u.String()
}

func hostFiles(t *testing.T) (string, RestoreTarget) {
	t.Helper()
	dir := t.TempDir()
	return dir, RestoreTarget{
		KEKFile:   filepath.Join(dir, "kek"),
		CAKeyFile: filepath.Join(dir, "ca-key"), CACertFile: filepath.Join(dir, "ca-cert"),
		TempDir: t.TempDir(),
	}
}

func assertNoFiles(t *testing.T, dirs ...string) {
	t.Helper()
	for _, dir := range dirs {
		if files, err := os.ReadDir(dir); err != nil || len(files) != 0 {
			t.Fatalf("restore left files in %s: %v, %v", dir, files, err)
		}
	}
}

func assertEmptyDatabase(t *testing.T, pool *pgxpool.Pool) {
	t.Helper()
	var empty bool
	if err := pool.QueryRow(t.Context(), `SELECT to_regnamespace('mimas') IS NULL AND to_regclass('public.goose_db_version') IS NULL`).Scan(&empty); err != nil || !empty {
		t.Fatalf("the target database was changed: %v", err)
	}
}

var uuidV4 = regexp.MustCompile(`^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`)

func TestRestoreLoadsVerifiedBackupInRecoveryMode(t *testing.T) {
	src := restoreFixture(t)
	ctx := t.Context()
	ownerURL, appURL, pool := emptyTarget(t, src.d, "r1")
	dir, target := hostFiles(t)
	target.DatabaseURL = ownerURL
	// An operator may paste the checksum in upper case.
	restored, err := Restore(ctx, pool, bytes.NewReader(src.ciphertext), []age.Identity{src.identity}, strings.ToUpper(src.result.SHA256), target)
	if err != nil {
		t.Fatal(err)
	}
	assertNoFiles(t, target.TempDir)
	if !uuidV4.MatchString(restored.RestoreID) || restored.Manifest.ControlEpoch != src.result.Manifest.ControlEpoch {
		t.Fatalf("restore result: %+v", restored)
	}
	mark, err := recovery.Current(ctx, pool)
	if err != nil || mark == nil {
		t.Fatalf("no recovery mark after restore: %v", err)
	}
	gap := mark.BackupCreatedAt.Sub(src.result.Manifest.CreatedAt)
	if mark.RestoreID != restored.RestoreID || mark.BackupSHA256 != src.result.SHA256 || mark.Phase != 1 || gap < -time.Microsecond || gap > time.Microsecond {
		t.Fatalf("recovery mark does not describe this restore: %+v", mark)
	}
	var marks int
	if err := pool.QueryRow(ctx, `SELECT count(*) FROM mimas.recovery_mode`).Scan(&marks); err != nil || marks != 1 {
		t.Fatalf("the mark from the copy was not replaced: %d, %v", marks, err)
	}
	if err := schema.CheckVersion(ctx, pool); err != nil {
		t.Fatalf("restored schema version: %v", err)
	}
	var nodes int
	if err := pool.QueryRow(ctx, `SELECT count(*) FROM mimas.nodes WHERE name = 'restore-node'`).Scan(&nodes); err != nil || nodes != 1 {
		t.Fatalf("restored data: %d, %v", nodes, err)
	}
	var actor, restoreID, digest, checks, copyID string
	if err := pool.QueryRow(ctx, `SELECT actor_kind, details->>'restore_id', details->>'backup_sha256', details->>'needs_check_commands',
		details->>'backup_restore_id' FROM mimas.audit_events WHERE action = 'panel.restore'`).Scan(&actor, &restoreID, &digest, &checks, &copyID); err != nil ||
		actor != "host" || restoreID != restored.RestoreID || digest != src.result.SHA256 || checks != "2" {
		t.Fatalf("restore audit event: %q %q %q %q %v", actor, restoreID, digest, checks, err)
	}
	// The audit names the restore the copy came from (ADR-0024 п. 2): the
	// restore_id the source panel had when the copy was made.
	if !uuidV4.MatchString(copyID) || copyID != restored.Manifest.RestoreID || copyID != src.restoreID || copyID == restored.RestoreID {
		t.Fatalf("restore_id of the copy: %q, manifest %q, source %q, new %q", copyID, restored.Manifest.RestoreID, src.restoreID, restored.RestoreID)
	}
	// The delivered and the queued command of the copy wait for a check
	// with this restore; the applied one is unchanged (ADR-0024 п. 3).
	var states string
	if err := pool.QueryRow(ctx, `SELECT string_agg(seq || ':' || state || ':' || coalesce(restore_id::text, '-') || ':' || (delivered_at IS NOT NULL), ',' ORDER BY seq)
		FROM mimas.commands`).Scan(&states); err != nil {
		t.Fatal(err)
	}
	want := "1:applied:-:true,2:needs_check:" + restored.RestoreID + ":true,3:needs_check:" + restored.RestoreID + ":false"
	if states != want {
		t.Fatalf("commands after restore:\n got %s\nwant %s", states, want)
	}
	// The cursors of the bot name the new restore (ADR-0024 п. 5), not the
	// restore_id of the copy.
	var installation string
	if err := pool.QueryRow(ctx, `SELECT string_agg(restore_id::text, ',') FROM mimas.installation`).Scan(&installation); err != nil ||
		installation != restored.RestoreID {
		t.Fatalf("restore_id of the installation: %q, want %q (%v)", installation, restored.RestoreID, err)
	}
	// "Needs attention" tells every role that the panel was restored
	// (ADR-0026 п. 9): one open critical alert for this restore.
	var alert string
	if err := pool.QueryRow(ctx, `SELECT string_agg(code || ':' || severity || ':' || state || ':' || resource_kind || ':' || resource_id
		|| ':' || coalesce(details->>'restore_id', '-') || ':' || coalesce(details->>'backup_created_at', '-'), ',')
		FROM mimas.alerts`).Scan(&alert); err != nil {
		t.Fatal(err)
	}
	if want := "panel.restored:critical:open:panel:" + restored.RestoreID + ":" + restored.RestoreID + ":" +
		restored.Manifest.CreatedAt.UTC().Format(time.RFC3339); alert != want {
		t.Fatalf("alerts after restore:\n got %s\nwant %s", alert, want)
	}

	// KEK -> DEK -> values open with the restored file; the CA is a pair.
	if runtime.GOOS != "windows" {
		info, err := os.Stat(target.KEKFile)
		if err != nil || info.Mode().Perm() != 0400 {
			t.Fatalf("restored KEK file mode: %v, %v", info, err)
		}
	}
	key, err := panelcrypto.LoadKeyFile(target.KEKFile)
	if err != nil {
		t.Fatal(err)
	}
	app, err := db.Open(ctx, appURL)
	if err != nil {
		t.Fatal(err)
	}
	defer app.Close()
	if _, err := panelcrypto.Open(ctx, app, key); err != nil {
		t.Fatalf("restored KEK does not open the restored keys: %v", err)
	}
	if _, err := pki.Load(target.CAKeyFile, target.CACertFile); err != nil {
		t.Fatalf("restored CA: %v", err)
	}
	if err := recovery.Refuse(ctx, app); !errors.Is(err, recovery.ErrActive) {
		t.Fatalf("restored panel would hand out access: %v", err)
	}
	if files, _ := os.ReadDir(dir); len(files) != 3 {
		t.Fatalf("restore wrote unexpected files: %v", files)
	}

	// A second restore of the same copy is another restore (ADR-0024 п. 2).
	ownerURL2, _, pool2 := emptyTarget(t, src.d, "r2")
	_, target2 := hostFiles(t)
	target2.DatabaseURL = ownerURL2
	again, err := Restore(ctx, pool2, bytes.NewReader(src.ciphertext), []age.Identity{src.identity}, src.result.SHA256, target2)
	if err != nil {
		t.Fatal(err)
	}
	if again.RestoreID == restored.RestoreID || !uuidV4.MatchString(again.RestoreID) {
		t.Fatal("two restores of one copy got the same restore_id")
	}
}

// repack rebuilds the archive with a changed manifest or part; the outer
// checksum and the part digests are valid for the new archive.
func repack(t *testing.T, src restoreSource, change func(*Manifest, map[string][]byte)) ([]byte, string) {
	t.Helper()
	parts := readArchiveParts(t, src.result.Path, src.identity)
	manifest := src.result.Manifest
	manifest.Parts = nil
	change(&manifest, parts)
	var inputs []Part
	for _, name := range []string{DatabasePart, KEKPart, CAKeyPart, CACertPart} {
		data := parts[name]
		inputs = append(inputs, Part{Name: name, Size: int64(len(data)), Open: func() (io.ReadCloser, error) {
			return io.NopCloser(bytes.NewReader(data)), nil
		}})
	}
	var out bytes.Buffer
	if _, err := Write(t.Context(), &out, src.recipients, manifest, inputs); err != nil {
		t.Fatal(err)
	}
	digest := sha256.Sum256(out.Bytes())
	return out.Bytes(), hex.EncodeToString(digest[:])
}

func TestRestoreRefusesBeforeChangingAnything(t *testing.T) {
	src := restoreFixture(t)
	original := func(*Manifest, map[string][]byte) {}
	wrong := strings.Repeat("0", 64)
	for i, test := range []struct {
		name    string
		archive func(*Manifest, map[string][]byte)
		digest  string
		setup   func(*RestoreTarget)
		source  bool // restore into the source database itself
		want    error
	}{
		{name: "wrong digest", archive: original, digest: wrong, want: ErrArchive},
		{name: "non-empty database", archive: original, source: true, want: errRestoreTarget},
		// Host files are checked before the copy is read (a wrong digest
		// would be reported otherwise).
		{name: "existing KEK file", archive: original, digest: wrong, setup: func(r *RestoreTarget) { mustWrite(t, r.KEKFile) }, want: errRestoreFiles},
		{name: "existing CA key file", archive: original, digest: wrong, setup: func(r *RestoreTarget) { mustWrite(t, r.CAKeyFile) }, want: errRestoreFiles},
		{name: "existing CA certificate file", archive: original, digest: wrong, setup: func(r *RestoreTarget) { mustWrite(t, r.CACertFile) }, want: errRestoreFiles},
		{name: "no kek_file", archive: original, digest: wrong, setup: func(r *RestoreTarget) { r.KEKFile = "" }, want: errRestoreFiles},
		{name: "half a CA configured", archive: original, digest: wrong, setup: func(r *RestoreTarget) { r.CACertFile = "" }, want: errRestoreFiles},
		{name: "CA not configured", archive: original, setup: func(r *RestoreTarget) { r.CAKeyFile, r.CACertFile = "", "" }, want: errRestoreFiles},
		{name: "pg_restore 17", archive: original, setup: func(r *RestoreTarget) { r.PGRestore = fakeTool(t, "pg_restore (PostgreSQL) 17.6") }, want: errRestoreTool},
		{name: "future schema", archive: func(m *Manifest, _ map[string][]byte) { m.SchemaVersion++ }, want: errRestoreVersion},
		{name: "PostgreSQL 17", archive: func(m *Manifest, _ map[string][]byte) { m.PostgreSQLVersion = "17.6" }, want: errRestoreVersion},
		{name: "CA pair", archive: func(_ *Manifest, parts map[string][]byte) { parts[CACertPart][0] = '!' }, want: errRestoreCA},
	} {
		t.Run(test.name, func(t *testing.T) {
			ciphertext, digest := repack(t, src, test.archive)
			if test.digest != "" {
				digest = test.digest
			}
			ownerURL, _, pool := emptyTarget(t, src.d, "refuse"+string(rune('a'+i)))
			if test.source {
				ownerURL, pool = src.d.OwnerURL, src.owner
			}
			dir, target := hostFiles(t)
			target.DatabaseURL = ownerURL
			if test.setup != nil {
				test.setup(&target)
			}
			before, _ := os.ReadDir(dir)
			_, err := Restore(t.Context(), pool, bytes.NewReader(ciphertext), []age.Identity{src.identity}, digest, target)
			if !errors.Is(err, test.want) {
				t.Fatalf("want %v, got %v", test.want, err)
			}
			if after, _ := os.ReadDir(dir); len(after) != len(before) {
				t.Fatalf("refused restore changed host files: %v -> %v", before, after)
			}
			assertNoFiles(t, target.TempDir)
			if !test.source {
				assertEmptyDatabase(t, pool)
			}
		})
	}
}

// fakeTool reports a version and succeeds at anything else, loading nothing.
func fakeTool(t *testing.T, version string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "pg_restore")
	script := "#!/bin/sh\nif [ \"$1\" = --version ]; then echo '" + version + "'; fi\ncat >/dev/null\n"
	if err := os.WriteFile(path, []byte(script), 0700); err != nil {
		t.Fatal(err)
	}
	return path
}

func mustWrite(t *testing.T, path string) {
	t.Helper()
	if err := os.WriteFile(path, []byte("existing"), 0600); err != nil {
		t.Fatal(err)
	}
}

func TestRestoreFailureLeavesNoUsablePanel(t *testing.T) {
	src := restoreFixture(t)
	original := func(*Manifest, map[string][]byte) {}
	for i, test := range []struct {
		name       string
		archive    func(*Manifest, map[string][]byte)
		otherOwner bool
		failAt     string
		want       error
		marked     bool
	}{
		// pg_restore keeps the copy's owner role; one transaction rolls back.
		{name: "other owner role", archive: original, otherOwner: true, want: errRestoreLoad},
		{name: "counters", archive: func(m *Manifest, _ map[string][]byte) { m.ControlEpoch++ }, want: errRestoreState},
		{name: "restore id", archive: func(m *Manifest, _ map[string][]byte) { m.RestoreID = "0b6f6d7e-8c1a-4f2b-9d3e-4a5b6c7d8e9f" }, want: errRestoreState},
		{name: "KEK", archive: func(_ *Manifest, parts map[string][]byte) { parts[KEKPart][0] ^= 1 }, want: errRestoreKEK},
		{name: "stopped after data", archive: original, failAt: "data", want: errStopped},
		{name: "stopped after mark", archive: original, failAt: "mark", want: errStopped, marked: true},
	} {
		t.Run(test.name, func(t *testing.T) {
			ciphertext, digest := repack(t, src, test.archive)
			ownerURL, _, pool := emptyTarget(t, src.d, "fail"+string(rune('a'+i)))
			if test.otherOwner {
				other := dbtest.Fresh(t)
				ownerURL = other.OwnerURL
				var err error
				pool, err = db.Open(t.Context(), ownerURL)
				if err != nil {
					t.Fatal(err)
				}
				defer pool.Close()
			}
			if test.failAt != "" {
				restoreCheckpoint = func(step string) error {
					if step == test.failAt {
						return errStopped
					}
					return nil
				}
				defer func() { restoreCheckpoint = func(string) error { return nil } }()
			}
			dir, target := hostFiles(t)
			target.DatabaseURL = ownerURL
			_, err := Restore(t.Context(), pool, bytes.NewReader(ciphertext), []age.Identity{src.identity}, digest, target)
			if !errors.Is(err, test.want) {
				t.Fatalf("want %v, got %v", test.want, err)
			}
			assertNoFiles(t, dir, target.TempDir)
			if test.otherOwner {
				assertEmptyDatabase(t, pool)
				return
			}
			// Whatever was loaded, serve refuses this database.
			if err := schema.CheckVersion(t.Context(), pool); !errors.Is(err, schema.ErrSchemaMismatch) {
				t.Fatalf("a partly restored database passes the version check: %v", err)
			}
			// The copy carries the mark of an earlier restore; only a mark
			// with a new restore_id belongs to this run.
			mark, err := recovery.Current(t.Context(), pool)
			fresh := mark != nil && mark.RestoreID != "00000000-0000-4000-8000-000000000001"
			if err != nil || fresh != test.marked {
				t.Fatalf("recovery mark after a failed restore: %+v, %v", mark, err)
			}
		})
	}
}

var errStopped = errors.New("test: restore stopped")
