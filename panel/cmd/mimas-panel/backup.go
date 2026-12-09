package main

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"io"
	"os"
	"runtime"
	"runtime/debug"
	"time"

	"filippo.io/age"
	"github.com/1mishots/mimas/panel/internal/backup"
	"github.com/1mishots/mimas/panel/internal/config"
)

// Set at release build time with -ldflags '-X main.buildVersion=v…'.
var buildVersion = "development"

func panelBuildVersion() string {
	if buildVersion != "development" {
		return buildVersion
	}
	if info, ok := debug.ReadBuildInfo(); ok {
		for _, s := range info.Settings {
			if s.Key == "vcs.revision" && s.Value != "" {
				return "development-" + s.Value
			}
		}
	}
	return buildVersion
}

func createBackup(ctx context.Context, cfg config.Config, out string) error {
	if cfg.Backup == nil {
		return backup.ErrRecipients
	}
	if err := backup.ValidateRecipients(cfg.Backup.Recipients); err != nil {
		return err
	}
	pool, err := openChecked(ctx, cfg.MigrateDatabaseURL())
	if err != nil {
		return err
	}
	defer pool.Close()
	options := backup.Options{Recipients: cfg.Backup.Recipients, KEKFile: cfg.KEKFile, RetentionDays: cfg.Backup.RetentionDays, Output: out, PanelVersion: panelBuildVersion()}
	if out == "" {
		options.Directory = cfg.Backup.Directory
	}
	if cfg.Control != nil {
		options.CAKeyFile = cfg.Control.CAKeyFile
		options.CACertFile = cfg.Control.CACertFile
	}
	result, err := backup.Create(ctx, pool, cfg.MigrateDatabaseURL(), options)
	if result.Path != "" {
		fmt.Printf("backup: %s\nSHA-256: %s\nkeep this checksum in a trusted place outside the panel\n", result.Path, result.SHA256)
	}
	return err
}

func checkBackupFile(ctx context.Context, command, path, identityPath, digest string) error {
	if path == "" || identityPath == "" || digest == "" {
		return fmt.Errorf("%s needs -in, -identity-file and a trusted -sha256; run it off-panel", command)
	}
	identities, err := readIdentities(identityPath)
	if err != nil {
		return err
	}
	archive, err := os.Open(path)
	if err != nil {
		return errors.New("cannot open encrypted backup")
	}
	defer archive.Close()
	if command == "rehearse-backup" {
		m, err := backup.Rehearse(ctx, archive, identities, digest, "")
		if err != nil {
			return err
		}
		ca := "absent from backup"
		if len(m.Parts) == 4 {
			ca = "verified"
		}
		fmt.Printf("backup rehearsal passed: schema %d, control epoch %d, %d node records, KEK verified, CA %s; temporary cluster removed\n",
			m.SchemaVersion, m.ControlEpoch, len(m.Nodes), ca)
		return nil
	}
	m, err := backup.Verify(ctx, archive, identities, digest, "")
	if err != nil {
		return err
	}
	fmt.Printf("backup verified: format %d, panel %s, schema %d, PostgreSQL %s, control epoch %d, restore_id %s\n", m.FormatVersion, m.PanelVersion, m.SchemaVersion, m.PostgreSQLVersion, m.ControlEpoch, m.RestoreID)
	return nil
}

func readIdentities(identityPath string) ([]age.Identity, error) {
	f, err := os.Open(identityPath)
	if err != nil {
		return nil, errors.New("cannot read private age identity file")
	}
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() || (runtime.GOOS != "windows" && info.Mode().Perm()&0077 != 0) {
		f.Close()
		return nil, errors.New("age identity file must be private and regular (chmod 600)")
	}
	data, err := io.ReadAll(io.LimitReader(f, 65537))
	f.Close()
	defer clear(data)
	if err != nil || len(data) > 65536 {
		return nil, errors.New("cannot read private age identity file")
	}
	identities, err := age.ParseIdentities(bytes.NewReader(data))
	if err != nil {
		return nil, errors.New("invalid age identity file")
	}
	return identities, nil
}

// restoreBackup loads a backup into an empty database on a clean host and
// leaves the panel in recovery mode (ADR-0024). It writes kek_file and the
// node CA files from the copy; none of them may exist yet.
func restoreBackup(ctx context.Context, cfg config.Config, path, identityPath, digest string) error {
	if path == "" || identityPath == "" || digest == "" {
		return errors.New("restore needs -in, -identity-file and the trusted -sha256 of the copy, kept outside the panel")
	}
	identities, err := readIdentities(identityPath)
	if err != nil {
		return err
	}
	archive, err := os.Open(path)
	if err != nil {
		return errors.New("cannot open encrypted backup")
	}
	defer archive.Close()
	pool, err := openChecked(ctx, cfg.MigrateDatabaseURL())
	if err != nil {
		return err
	}
	defer pool.Close()
	target := backup.RestoreTarget{DatabaseURL: cfg.MigrateDatabaseURL(), KEKFile: cfg.KEKFile}
	if cfg.Control != nil {
		target.CAKeyFile, target.CACertFile = cfg.Control.CAKeyFile, cfg.Control.CACertFile
	}
	r, err := backup.Restore(ctx, pool, archive, identities, digest, target)
	if err != nil {
		return err
	}
	fmt.Printf("restore finished: restore_id %s; copy of %s from restore_id %s, schema %d, control epoch %d, %d node records\n",
		r.RestoreID, r.Manifest.CreatedAt.UTC().Format(time.RFC3339), r.Manifest.RestoreID, r.Manifest.SchemaVersion, r.Manifest.ControlEpoch, len(r.Manifest.Nodes))
	fmt.Println("the panel is in recovery mode: it hands out no access, leases or commands until the reconciliation (ADR-0024)")
	return nil
}
