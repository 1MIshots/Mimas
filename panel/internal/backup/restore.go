package backup

import (
	"archive/tar"
	"context"
	"crypto/rand"
	"encoding/hex"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"os"
	"os/exec"
	"regexp"
	"slices"
	"time"

	"filippo.io/age"
	"github.com/1mishots/mimas/panel/internal/alerts"
	"github.com/1mishots/mimas/panel/internal/audit"
	"github.com/1mishots/mimas/panel/internal/commands"
	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"github.com/1mishots/mimas/panel/internal/pki"
	"github.com/1mishots/mimas/panel/internal/schema"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
)

var (
	errRestoreTarget  = errors.New("restore needs an empty database: the target already has the mimas schema or a migration table")
	errRestoreFiles   = errors.New("restore writes kek_file and, for a backup with the node CA, control.ca_key_file and ca_cert_file as new files: configure them and move any existing file away")
	errRestoreVersion = errors.New("restore needs a backup from PostgreSQL 18 with this panel's schema version")
	errRestoreTool    = errors.New("restore needs PostgreSQL 18 pg_restore")
	errRestoreCA      = errors.New("the node CA in the backup is not a valid key and certificate pair")
	errRestoreLoad    = errors.New("pg_restore could not load the backup: restore as the backup's schema owner role (normally mimas_owner) into an empty PostgreSQL 18 database where the role mimas_app exists")
	errRestoreState   = errors.New("the restored database does not match the backup manifest")
	errRestoreKEK     = errors.New("the KEK in the backup cannot open the restored key registry")
)

// restoreCheckpoint lets tests stop a restore between its database steps.
var restoreCheckpoint = func(string) error { return nil }

// RestoreTarget is the clean host: the schema owner's connection to an empty
// database and the paths of key files that must not exist yet.
type RestoreTarget struct {
	DatabaseURL string
	KEKFile     string
	CAKeyFile   string
	CACertFile  string
	PGRestore   string
	TempDir     string
}

type Restored struct {
	Manifest  Manifest
	RestoreID string
}

// Restore loads a verified backup into an empty database and puts the panel
// into recovery mode (ADR-0024): nothing is handed out until reconciliation.
//
// The archive is checked completely (trusted checksum, the whole age stream,
// manifest and part digests) before pg_restore reads a byte of it. The data
// are loaded without the migration table first; the recovery mark and its
// audit event follow; the migration table comes last. Until that last step
// serve refuses the database (schema version), so restored data never become
// usable without the mark. Files are written new and removed on failure.
func Restore(ctx context.Context, pool *pgxpool.Pool, src io.Reader, identities []age.Identity, expectedSHA256 string, target RestoreTarget) (Restored, error) {
	if pool == nil || target.DatabaseURL == "" {
		return Restored{}, errRestoreTarget
	}
	if target.KEKFile == "" || (target.CAKeyFile == "") != (target.CACertFile == "") {
		return Restored{}, errRestoreFiles
	}
	for _, path := range []string{target.KEKFile, target.CAKeyFile, target.CACertFile} {
		if _, err := os.Lstat(path); path != "" && !errors.Is(err, fs.ErrNotExist) {
			return Restored{}, errRestoreFiles
		}
	}
	if err := requireEmpty(ctx, pool); err != nil {
		return Restored{}, err
	}
	tool, err := restoreTool(ctx, target.PGRestore)
	if err != nil {
		return Restored{}, err
	}
	var id string
	m, err := verifyArchive(ctx, src, identities, expectedSHA256, target.TempDir, func(m Manifest, plain io.Reader) error {
		expected, err := schema.ExpectedVersion()
		if err != nil || m.SchemaVersion != expected || !postgres18(m.PostgreSQLVersion) {
			return errRestoreVersion
		}
		// verifyArchive accepted the checksum, so it is valid hex.
		raw, _ := hex.DecodeString(expectedSHA256)
		digest := hex.EncodeToString(raw)
		id, err = newRestoreID()
		if err != nil {
			return err
		}
		return restoreVerified(ctx, pool, tar.NewReader(&archiveContextReader{ctx: ctx, reader: plain}), m, digest, id, tool, target)
	})
	if err != nil {
		return Restored{}, err
	}
	return Restored{Manifest: m, RestoreID: id}, nil
}

func restoreVerified(ctx context.Context, pool *pgxpool.Pool, tr *tar.Reader, m Manifest, digest, id, tool string, target RestoreTarget) (err error) {
	work, err := os.MkdirTemp(target.TempDir, "mimas-restore-*")
	if err != nil {
		return errors.New("cannot create the private restore directory")
	}
	defer os.RemoveAll(work)
	if err := nextRehearsalPart(tr, DatabasePart); err != nil {
		return err
	}
	dump, err := sealSpool(work, tr)
	if err != nil {
		return err
	}
	if err := nextRehearsalPart(tr, KEKPart); err != nil {
		return err
	}
	var key [32]byte
	defer clear(key[:])
	if _, err := io.ReadFull(tr, key[:]); err != nil {
		return ErrArchive
	}
	var ca *pki.CA
	// The verified archive has either just the dump and the KEK or both CA parts.
	if len(m.Parts) == 4 {
		if ca, err = readRestoreCA(tr); err != nil {
			return err
		}
	}
	env, err := connectionFiles(target.DatabaseURL, work)
	if err != nil {
		return errRestoreLoad
	}

	var written []string
	defer func() {
		if err != nil {
			for _, path := range written {
				_ = os.Remove(path)
			}
		}
	}()
	if err := panelcrypto.WriteKeyFile(target.KEKFile, key); err != nil {
		return errRestoreFiles
	}
	written = append(written, target.KEKFile)
	if ca != nil {
		// Unconfigured CA paths are refused here as well: the copy's CA is
		// never dropped silently.
		if err := ca.WriteFiles(target.CAKeyFile, target.CACertFile); err != nil {
			return errRestoreFiles
		}
		written = append(written, target.CAKeyFile, target.CACertFile)
	}

	// One transaction: on failure the target stays empty.
	if err := runRestore(ctx, tool, env, dump, "--exclude-schema=public"); err != nil {
		return err
	}
	// From here on the target holds restored data without the migration table.
	if err := restoreCheckpoint("data"); err != nil {
		return incomplete(err)
	}
	if err := markRestore(ctx, pool, m, key, digest, id); err != nil {
		return incomplete(err)
	}
	if err := restoreCheckpoint("mark"); err != nil {
		return incomplete(err)
	}
	if err := runRestore(ctx, tool, env, dump, "--schema=public"); err != nil {
		return incomplete(err)
	}
	return nil
}

func incomplete(err error) error {
	return fmt.Errorf("%w; the target database is incomplete and serve refuses it: drop and recreate it before another restore", err)
}

func requireEmpty(ctx context.Context, pool *pgxpool.Pool) error {
	var empty bool
	if err := pool.QueryRow(ctx, `SELECT to_regnamespace('mimas') IS NULL AND to_regclass('public.goose_db_version') IS NULL`).Scan(&empty); err != nil {
		return errors.Join(errors.New("cannot inspect the target database"), ctx.Err())
	}
	if !empty {
		return errRestoreTarget
	}
	return nil
}

var restoreToolVersion = regexp.MustCompile(`^pg_restore \(PostgreSQL\) 18(?:\.|\s|$)`)

func restoreTool(ctx context.Context, executable string) (string, error) {
	if executable == "" {
		executable = "pg_restore"
	}
	path, err := exec.LookPath(executable)
	if err != nil {
		return "", errRestoreTool
	}
	version, err := exec.CommandContext(ctx, path, "--version").Output()
	if err != nil || len(version) > 1024 || !restoreToolVersion.Match(version) {
		return "", errors.Join(errRestoreTool, ctx.Err())
	}
	return path, nil
}

// sealSpool keeps the decrypted dump on disk only under a one-time age key
// that never leaves this process, so it can be read twice.
func sealSpool(dir string, r io.Reader) (func() (io.ReadCloser, error), error) {
	identity, err := age.GenerateX25519Identity()
	if err != nil {
		return nil, errRestoreLoad
	}
	f, err := os.CreateTemp(dir, "dump-encrypted-*")
	if err != nil {
		return nil, errors.New("cannot create the private restore spool")
	}
	name := f.Name()
	w, err := age.Encrypt(f, identity.Recipient())
	if err == nil {
		_, err = io.Copy(w, r)
	}
	if err == nil {
		err = w.Close()
	}
	if closed := f.Close(); err == nil {
		err = closed
	}
	if err != nil {
		return nil, errors.Join(ErrArchive, err)
	}
	return func() (io.ReadCloser, error) {
		file, err := os.Open(name)
		if err != nil {
			return nil, errRestoreLoad
		}
		plain, err := age.Decrypt(file, identity)
		if err != nil {
			file.Close()
			return nil, errRestoreLoad
		}
		return &dumpReader{Reader: plain, Closer: file}, nil
	}, nil
}

func runRestore(ctx context.Context, tool string, env []string, open func() (io.ReadCloser, error), selection string) error {
	dump, err := open()
	if err != nil {
		return err
	}
	defer dump.Close()
	// The copy keeps its owner and grants: a different owner role fails.
	// stderr is discarded: libpq diagnostics may include credentials.
	cmd := exec.CommandContext(ctx, tool, "--format=custom", "--exit-on-error", "--single-transaction",
		"--no-password", "--dbname=service=mimas_backup", selection)
	cmd.Env = env
	cmd.Stdin = dump
	cmd.Stdout = io.Discard
	cmd.Stderr = io.Discard
	if err := cmd.Run(); err != nil {
		return errors.Join(errRestoreLoad, ctx.Err())
	}
	return nil
}

func readRestoreCA(tr *tar.Reader) (*pki.CA, error) {
	if err := nextRehearsalPart(tr, CAKeyPart); err != nil {
		return nil, err
	}
	private, err := io.ReadAll(tr)
	defer clear(private)
	if err != nil {
		return nil, ErrArchive
	}
	if err := nextRehearsalPart(tr, CACertPart); err != nil {
		return nil, err
	}
	cert, err := io.ReadAll(tr)
	if err != nil {
		return nil, ErrArchive
	}
	ca, err := pki.LoadPEM(private, cert)
	if err != nil {
		return nil, errRestoreCA
	}
	return ca, nil
}

// markRestore checks the loaded data against the manifest and the KEK, then
// replaces any mark from the copy with this restore's, leaves the commands
// open in the copy for a check and audits it.
func markRestore(ctx context.Context, pool *pgxpool.Pool, m Manifest, key [32]byte, digest, id string) error {
	return pgx.BeginFunc(ctx, pool, func(tx pgx.Tx) error {
		var got Manifest
		if err := loadSnapshotMarks(ctx, tx, &got); err != nil ||
			got.RestoreID != m.RestoreID || got.ControlEpoch != m.ControlEpoch || got.ChangeHighWater != m.ChangeHighWater ||
			!slices.Equal(got.Nodes, m.Nodes) || !slices.Equal(got.AccessStates, m.AccessStates) {
			return errRestoreState
		}
		if err := panelcrypto.ValidateBackupKeyBytes(ctx, tx, key); err != nil {
			return errRestoreKEK
		}
		if _, err := tx.Exec(ctx, `DELETE FROM mimas.recovery_mode`); err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, `INSERT INTO mimas.recovery_mode (restore_id, backup_sha256, backup_created_at) VALUES ($1, $2, $3)`,
			id, digest, m.CreatedAt); err != nil {
			return err
		}
		// The bot's cursors name this restore, never the copy (ADR-0024 п. 5).
		if _, err := tx.Exec(ctx, `INSERT INTO mimas.installation (restore_id) VALUES ($1)
			ON CONFLICT (singleton) DO UPDATE SET restore_id = excluded.restore_id`, id); err != nil {
			return err
		}
		// Commands open in the copy may have run after it: never resend them.
		checks, err := commands.MarkRestored(ctx, tx, id)
		if err != nil {
			return err
		}
		// Every role sees it in "needs attention" (ADR-0026 п. 9).
		if err := alerts.Raise(ctx, tx, alerts.Alert{Code: alerts.CodePanelRestored, ResourceKind: "panel", ResourceID: id,
			Details: map[string]string{"restore_id": id, "backup_created_at": m.CreatedAt.UTC().Format(time.RFC3339)}}); err != nil {
			return err
		}
		return audit.Record(ctx, tx, audit.Event{Action: "panel.restore", TargetKind: "panel",
			Details: map[string]any{
				"restore_id": id, "backup_sha256": digest, "backup_created_at": m.CreatedAt.UTC().Format(time.RFC3339Nano),
				"schema_version": m.SchemaVersion, "control_epoch": m.ControlEpoch, "nodes": len(m.Nodes),
				"needs_check_commands": checks, "backup_restore_id": m.RestoreID,
			},
			Actor: &audit.Actor{Kind: audit.ActorHost}})
	})
}

// newRestoreID is a fresh random UUID v4 from crypto/rand (ADR-0024 п. 2):
// never taken or derived from the copy.
func newRestoreID() (string, error) {
	var b [16]byte
	if _, err := rand.Read(b[:]); err != nil {
		return "", errors.New("cannot create a restore id")
	}
	b[6] = b[6]&0x0f | 0x40
	b[8] = b[8]&0x3f | 0x80
	h := hex.EncodeToString(b[:])
	return h[0:8] + "-" + h[8:12] + "-" + h[12:16] + "-" + h[16:20] + "-" + h[20:32], nil
}
