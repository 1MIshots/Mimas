package config

import (
	"fmt"
	"log/slog"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func onWindows() bool { return runtime.GOOS == "windows" }

// ADR-0025: `migrate` connects as the owner of the schema, `serve` as the
// application role, each from a file of its own. `serve` never reads the
// owner's file (its unit does not even get it), and `migrate` does not need
// the application's file.

const ownerDSN = "postgres://mimas_owner:0wner-secret@127.0.0.1:5432/mimas?sslmode=disable"

func withRoles(t *testing.T, extra string) (path, dir, ownerFile, appFile string) {
	t.Helper()
	dir = t.TempDir()
	appFile = write(t, dir, "database-url", dsn+"\n", 0o600)
	ownerFile = write(t, dir, "migrate-database-url", ownerDSN+"\n", 0o600)
	body := fmt.Sprintf(`{"listen":"127.0.0.1:8080","database_url_file":%q,"migrate_database_url_file":%q,"authorization_lease_ttl":"1h"%s}`,
		appFile, ownerFile, extra)
	return write(t, dir, "panel.json", body, 0o600), dir, ownerFile, appFile
}

func TestMigrateReadsOnlyTheOwnersFile(t *testing.T) {
	_, dir, ownerFile, _ := withRoles(t, "")
	// The application's file is missing: migrate does not need it.
	body := fmt.Sprintf(`{"listen":"127.0.0.1:8080","database_url_file":%q,"migrate_database_url_file":%q,"authorization_lease_ttl":"1h"}`,
		filepath.Join(dir, "absent"), ownerFile)
	path := write(t, dir, "migrate.json", body, 0o600)
	cfg, err := LoadForMigrate(path)
	if err != nil {
		t.Fatal(err)
	}
	if cfg.MigrateDatabaseURL() != ownerDSN || cfg.DatabaseURL() != "" {
		t.Fatalf("migrate got %q and %q", cfg.MigrateDatabaseURL(), cfg.DatabaseURL())
	}
	if _, err := Load(path); err == nil {
		t.Fatal("serve settings without the application's file were accepted")
	}
}

func TestServeNeverReadsTheOwnersFile(t *testing.T) {
	_, dir, _, appFile := withRoles(t, "")
	// The owner's file is unreadable for serve (here: missing; on a host:
	// not given to its unit). Serve still starts from its own file.
	body := fmt.Sprintf(`{"listen":"127.0.0.1:8080","database_url_file":%q,"migrate_database_url_file":%q,"authorization_lease_ttl":"1h"}`,
		appFile, filepath.Join(dir, "absent"))
	path := write(t, dir, "serve.json", body, 0o600)
	cfg, err := Load(path)
	if err != nil {
		t.Fatal(err)
	}
	if cfg.DatabaseURL() != dsn || cfg.MigrateDatabaseURL() != "" {
		t.Fatalf("serve got %q and %q", cfg.DatabaseURL(), cfg.MigrateDatabaseURL())
	}
}

func TestMigrateNeedsAFileOfItsOwn(t *testing.T) {
	path, dir, _, appFile := withRoles(t, "")
	if _, err := LoadForMigrate(path); err != nil {
		t.Fatal(err)
	}
	missing := write(t, dir, "no-owner.json", fmt.Sprintf(`{"listen":"127.0.0.1:8080","database_url_file":%q,"authorization_lease_ttl":"1h"}`,
		appFile), 0o600)
	// The message names the setting and why migrate needs it.
	if _, err := LoadForMigrate(missing); err == nil || !strings.Contains(err.Error(), "migrate_database_url_file is required for migrate") {
		t.Fatalf("migrate without the owner's file: %v", err)
	}
	same := write(t, dir, "same.json", fmt.Sprintf(`{"listen":"127.0.0.1:8080","database_url_file":%q,"migrate_database_url_file":%q,"authorization_lease_ttl":"1h"}`,
		appFile, appFile), 0o600)
	for name, load := range map[string]func(string) (Config, error){"serve": Load, "migrate": LoadForMigrate} {
		if _, err := load(same); err == nil {
			t.Fatalf("%s accepted one file for both roles", name)
		}
	}
	public := write(t, dir, "public-owner", ownerDSN+"\n", 0o644)
	open := write(t, dir, "open.json", fmt.Sprintf(`{"listen":"127.0.0.1:8080","database_url_file":%q,"migrate_database_url_file":%q,"authorization_lease_ttl":"1h"}`,
		appFile, public), 0o600)
	if _, err := LoadForMigrate(open); err == nil && !onWindows() {
		t.Fatal("an owner's file readable by others was accepted")
	}
}

func TestAuditRetentionIsAYearByDefaultAndNeverUnderNinetyDays(t *testing.T) {
	path, _, _, _ := withRoles(t, "")
	cfg, err := Load(path)
	if err != nil || cfg.AuditRetentionDays != 365 {
		t.Fatalf("default retention %d, %v", cfg.AuditRetentionDays, err)
	}
	for value, ok := range map[string]bool{"90": true, "400": true, "3650": true, "89": false, "0": false, "-1": false, "3651": false, `"365"`: false} {
		path, _, _, _ := withRoles(t, `,"audit_retention_days":`+value)
		cfg, err := Load(path)
		if ok != (err == nil) {
			t.Errorf("audit_retention_days %s: %v", value, err)
		}
		if ok && fmt.Sprint(cfg.AuditRetentionDays) != value {
			t.Errorf("audit_retention_days %s read as %d", value, cfg.AuditRetentionDays)
		}
	}
}

func TestTheOwnersURLNeverAppears(t *testing.T) {
	path, _, _, _ := withRoles(t, "")
	cfg, err := LoadForMigrate(path)
	if err != nil {
		t.Fatal(err)
	}
	var logged strings.Builder
	slog.New(slog.NewJSONHandler(&logged, nil)).Info("settings", "config", cfg)
	for _, text := range []string{fmt.Sprint(cfg), fmt.Sprintf("%+v", cfg), fmt.Sprintf("%#v", cfg), fmt.Sprintf("%v", &cfg), logged.String()} {
		if strings.Contains(text, "0wner-secret") {
			t.Fatalf("owner's secret printed: %s", text)
		}
	}
}
