package config

import (
	"fmt"
	"strings"
	"testing"
)

func TestBackupSettingsAreOptionalAndUseOnlyTheOwnerConnection(t *testing.T) {
	dir := t.TempDir()
	owner := write(t, dir, "owner-url", dsn, 0600)
	path := write(t, dir, "panel.json", fmt.Sprintf(`{"listen":"127.0.0.1:8080","database_url_file":"missing-app-file","migrate_database_url_file":%q,"authorization_lease_ttl":"1h","backup":{"directory":"/var/lib/mimas/backups","recipients":["public-recipient-placeholder"]}}`, owner), 0600)
	cfg, err := LoadForMigrate(path)
	if err != nil {
		t.Fatal(err)
	}
	if cfg.MigrateDatabaseURL() != dsn || cfg.DatabaseURL() != "" {
		t.Fatal("backup loader read the application URL")
	}
	// An incomplete recipient list keeps serve usable; backup itself refuses it.
	if strings.Contains(fmt.Sprintf("%+v", cfg), "public-recipient-placeholder") {
		t.Fatal("backup configuration escaped redaction")
	}
}

func TestBackupRetentionCannotBeLessThanSevenDays(t *testing.T) {
	dir := t.TempDir()
	owner := write(t, dir, "owner-url", dsn, 0600)
	for _, days := range []int{-1, 6, 3651} {
		path := write(t, dir, "panel.json", fmt.Sprintf(`{"listen":"127.0.0.1:8080","migrate_database_url_file":%q,"authorization_lease_ttl":"1h","backup":{"retention_days":%d}}`, owner, days), 0600)
		if _, err := LoadForMigrate(path); err == nil || !strings.Contains(err.Error(), "retention_days") {
			t.Fatalf("invalid retention accepted: %v", err)
		}
	}
}
