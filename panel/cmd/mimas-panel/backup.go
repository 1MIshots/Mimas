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
	f, err := os.Open(identityPath)
	if err != nil {
		return errors.New("cannot read private age identity file")
	}
	info, err := f.Stat()
	if err != nil || !info.Mode().IsRegular() || (runtime.GOOS != "windows" && info.Mode().Perm()&0077 != 0) {
		f.Close()
		return errors.New("age identity file must be private and regular (chmod 600)")
	}
	data, err := io.ReadAll(io.LimitReader(f, 65537))
	f.Close()
	defer clear(data)
	if err != nil || len(data) > 65536 {
		return errors.New("cannot read private age identity file")
	}
	identities, err := age.ParseIdentities(bytes.NewReader(data))
	if err != nil {
		return errors.New("invalid age identity file")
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
	fmt.Printf("backup verified: format %d, panel %s, schema %d, PostgreSQL %s, control epoch %d\n", m.FormatVersion, m.PanelVersion, m.SchemaVersion, m.PostgreSQLVersion, m.ControlEpoch)
	return nil
}
