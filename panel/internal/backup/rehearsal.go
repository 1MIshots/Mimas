package backup

import (
	"archive/tar"
	"context"
	"errors"
	"fmt"
	"io"
	"slices"
	"strings"

	"filippo.io/age"
	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"github.com/1mishots/mimas/panel/internal/pki"
	"github.com/1mishots/mimas/panel/internal/schema"
	"github.com/jackc/pgx/v5"
)

var (
	errRehearsalVersion = errors.New("rehearsal needs a backup from PostgreSQL 18 with this panel's schema version")
	errRehearsalRestore = errors.New("pg_restore could not load the backup into the temporary cluster")
	errRehearsalState   = errors.New("rehearsal database does not match the backup manifest")
	errRehearsalKEK     = errors.New("rehearsal KEK cannot open the restored key registry")
	errRehearsalCA      = errors.New("rehearsal CA private key and certificate do not form a valid pair")
)

// Rehearse verifies a backup, restores it into its own disposable PostgreSQL
// cluster and checks the restored snapshot. No target database is accepted.
func Rehearse(ctx context.Context, src io.Reader, identities []age.Identity, expectedSHA256, tempDir string) (Manifest, error) {
	return verifyArchive(ctx, src, identities, expectedSHA256, tempDir, func(m Manifest, plain io.Reader) error {
		expected, err := schema.ExpectedVersion()
		if err != nil || m.SchemaVersion != expected || !postgres18(m.PostgreSQLVersion) {
			return errRehearsalVersion
		}
		tr := tar.NewReader(&archiveContextReader{ctx: ctx, reader: plain})
		if err := nextRehearsalPart(tr, DatabasePart); err != nil {
			return err
		}
		return withRehearsalDB(ctx, tempDir, func(c rehearsalDB) error {
			return checkRehearsal(ctx, c, tr, m)
		})
	})
}

func postgres18(version string) bool {
	release, _, _ := strings.Cut(strings.TrimSpace(version), " ")
	major, _, _ := strings.Cut(release, ".")
	return major == "18"
}

func nextRehearsalPart(tr *tar.Reader, name string) error {
	header, err := tr.Next()
	if err != nil || header.Name != name {
		return ErrArchive
	}
	return nil
}

func checkRehearsal(ctx context.Context, c rehearsalDB, tr *tar.Reader, m Manifest) error {
	if err := c.restore(ctx, tr); err != nil {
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

	cfg, err := c.config(rehearsalOwner, rehearsalDatabase)
	if err != nil {
		return err
	}
	conn, err := pgx.ConnectConfig(ctx, cfg)
	if err != nil {
		return fmt.Errorf("%w: cannot connect to restored database", errRehearsalState)
	}
	defer conn.Close(ctx)
	tx, err := conn.BeginTx(ctx, pgx.TxOptions{AccessMode: pgx.ReadOnly})
	if err != nil {
		return errRehearsalState
	}
	defer tx.Rollback(ctx)
	var got Manifest
	if err := tx.QueryRow(ctx, snapshotSchemaVersion).Scan(&got.SchemaVersion); err != nil || got.SchemaVersion != m.SchemaVersion {
		return errRehearsalState
	}
	if err := loadSnapshotMarks(ctx, tx, &got); err != nil ||
		got.RestoreID != m.RestoreID || got.ControlEpoch != m.ControlEpoch || got.ChangeHighWater != m.ChangeHighWater ||
		!slices.Equal(got.Nodes, m.Nodes) || !slices.Equal(got.AccessStates, m.AccessStates) {
		return errRehearsalState
	}
	if err := panelcrypto.ValidateBackupKeyBytes(ctx, tx, key); err != nil {
		return errRehearsalKEK
	}
	return checkRehearsalCA(tr, m)
}

func checkRehearsalCA(tr *tar.Reader, m Manifest) error {
	// The verified archive contains either just the DB and KEK or both CA parts.
	if len(m.Parts) == 2 {
		return nil
	}
	if err := nextRehearsalPart(tr, CAKeyPart); err != nil {
		return err
	}
	private, err := io.ReadAll(tr)
	defer clear(private)
	if err != nil {
		return ErrArchive
	}
	if err := nextRehearsalPart(tr, CACertPart); err != nil {
		return err
	}
	cert, err := io.ReadAll(tr)
	if err != nil {
		return ErrArchive
	}
	if _, err := pki.LoadPEM(private, cert); err != nil {
		return errRehearsalCA
	}
	return nil
}
