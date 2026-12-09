package config

import (
	"bytes"
	"crypto/ed25519"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/epochadvance"
)

const dsn = "postgres://mimas:s3cret-value@127.0.0.1:5432/mimas?sslmode=disable"

func write(t *testing.T, dir, name, body string, mode os.FileMode) string {
	t.Helper()
	path := filepath.Join(dir, name)
	if err := os.WriteFile(path, []byte(body), mode); err != nil {
		t.Fatal(err)
	}
	if err := os.Chmod(path, mode); err != nil {
		t.Fatal(err)
	}
	return path
}

func valid(t *testing.T, ttl string) (string, string) {
	t.Helper()
	dir := t.TempDir()
	secret := write(t, dir, "database-url", dsn+"\n", 0o600)
	body := fmt.Sprintf(`{"listen":"127.0.0.1:8080","database_url_file":%q,"authorization_lease_ttl":%q}`, secret, ttl)
	return write(t, dir, "panel.json", body, 0o600), dir
}

func TestLoadReadsSettingsAndTheDatabaseURLFile(t *testing.T) {
	path, _ := valid(t, "6h")
	cfg, err := Load(path)
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Listen != "127.0.0.1:8080" || cfg.AuthorizationLeaseTTL != 6*time.Hour ||
		cfg.ShutdownTimeout != DefaultShutdownTimeout || cfg.DatabaseURL() != dsn {
		t.Fatalf("config = %+v", cfg)
	}
}

func TestAuthorizationLeaseTTLIsRequiredAndBounded(t *testing.T) {
	if path, _ := valid(t, ""); true {
		if _, err := Load(path); err == nil || !strings.Contains(err.Error(), "authorization_lease_ttl is required") {
			t.Fatalf("missing TTL must be reported as required (no default): %v", err)
		}
	}
	for name, ttl := range map[string]string{
		"too short":      "59s",
		"too long":       "169h",
		"not a duration": "six hours",
	} {
		path, _ := valid(t, ttl)
		if _, err := Load(path); err == nil || !strings.Contains(err.Error(), "authorization_lease_ttl") {
			t.Fatalf("%s TTL accepted or unexplained: %v", name, err)
		}
	}
	for _, ttl := range []string{"1m", "168h"} {
		path, _ := valid(t, ttl)
		if _, err := Load(path); err != nil {
			t.Fatalf("boundary TTL %s refused: %v", ttl, err)
		}
	}
}

func TestUnknownFieldsAndTrailingDataAreRefused(t *testing.T) {
	dir := t.TempDir()
	secret := write(t, dir, "database-url", dsn, 0o600)
	for name, body := range map[string]string{
		"unknown field": fmt.Sprintf(`{"listen":"127.0.0.1:8080","database_url_file":%q,"authorization_lease_ttl":"1h","debug":true}`, secret),
		"trailing data": fmt.Sprintf(`{"listen":"127.0.0.1:8080","database_url_file":%q,"authorization_lease_ttl":"1h"} {}`, secret),
	} {
		path := write(t, dir, "panel.json", body, 0o600)
		if _, err := Load(path); err == nil {
			t.Fatalf("%s accepted", name)
		}
	}
}

func TestLoadRequiresEOFWithOnlyTrailingWhitespace(t *testing.T) {
	for name, suffix := range map[string]string{
		"closing array":                    "]",
		"closing object":                   "}",
		"whitespace then closing array":    " \n ]",
		"closing array then another value": "] {}",
	} {
		t.Run(name, func(t *testing.T) {
			path, _ := valid(t, "1h")
			body, err := os.ReadFile(path)
			if err != nil {
				t.Fatal(err)
			}
			if err := os.WriteFile(path, append(body, suffix...), 0o600); err != nil {
				t.Fatal(err)
			}
			if _, err := Load(path); err == nil {
				t.Fatal("malformed trailing data accepted")
			}
		})
	}
	t.Run("only whitespace is allowed", func(t *testing.T) {
		path, _ := valid(t, "1h")
		body, err := os.ReadFile(path)
		if err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, append(body, " \t\r\n"...), 0o600); err != nil {
			t.Fatal(err)
		}
		if _, err := Load(path); err != nil {
			t.Fatal(err)
		}
	})
}

func TestListenMustBeAnExplicitHostAndPort(t *testing.T) {
	dir := t.TempDir()
	secret := write(t, dir, "database-url", dsn, 0o600)
	for _, listen := range []string{"", "8080", ":8080", "127.0.0.1:", "127.0.0.1:0", "127.0.0.1:70000", "127.0.0.1:http", "127.0.0.1:08080", "127.0.0.1:+8080"} {
		body := fmt.Sprintf(`{"listen":%q,"database_url_file":%q,"authorization_lease_ttl":"1h"}`, listen, secret)
		if _, err := Load(write(t, dir, "panel.json", body, 0o600)); err == nil {
			t.Fatalf("listen %q accepted", listen)
		}
	}
}

func TestDatabaseURLFileMustExistBeNonEmptyAndPrivate(t *testing.T) {
	dir := t.TempDir()
	cases := map[string]string{
		"missing": filepath.Join(dir, "absent"),
		"empty":   write(t, dir, "empty", " \n", 0o600),
	}
	if runtime.GOOS != "windows" { // POSIX permission bits are not meaningful on Windows
		cases["group readable"] = write(t, dir, "shared", dsn, 0o640)
	}
	for name, secret := range cases {
		body := fmt.Sprintf(`{"listen":"127.0.0.1:8080","database_url_file":%q,"authorization_lease_ttl":"1h"}`, secret)
		if _, err := Load(write(t, dir, "panel.json", body, 0o600)); err == nil {
			t.Fatalf("%s database URL file accepted", name)
		}
	}
}

func TestTheDatabaseURLNeverAppearsInFormattedConfigOrErrors(t *testing.T) {
	path, dir := valid(t, "6h")
	cfg, err := Load(path)
	if err != nil {
		t.Fatal(err)
	}
	var logged strings.Builder
	slog.New(slog.NewJSONHandler(&logged, nil)).Info("settings", "config", cfg)
	for _, text := range []string{fmt.Sprint(cfg), fmt.Sprintf("%v", cfg), fmt.Sprintf("%+v", cfg), fmt.Sprintf("%#v", cfg),
		fmt.Sprintf("%v", &cfg), logged.String()} {
		if strings.Contains(text, "s3cret-value") {
			t.Fatalf("database secret printed: %s", text)
		}
	}
	bad := write(t, dir, "panel-bad.json", fmt.Sprintf(`{"listen":"x","database_url_file":%q,"authorization_lease_ttl":"1h"}`,
		filepath.Join(dir, "database-url")), 0o600)
	if _, err := Load(bad); err == nil || strings.Contains(err.Error(), "s3cret-value") {
		t.Fatalf("error leaks or is missing: %v", err)
	}
}

func TestMissingConfigFileIsAnError(t *testing.T) {
	if _, err := Load(filepath.Join(t.TempDir(), "none.json")); !errors.Is(err, os.ErrNotExist) {
		t.Fatalf("missing config = %v", err)
	}
}

// ADR-0019: the control endpoint block is optional; when present, every
// field is required.
func TestControlSettingsAreOptionalButComplete(t *testing.T) {
	path, _ := valid(t, "6h")
	cfg, err := Load(path)
	if err != nil || cfg.Control != nil {
		t.Fatalf("without a control block: %+v %v", cfg.Control, err)
	}
	dir := t.TempDir()
	secret := write(t, dir, "database-url", dsn+"\n", 0o600)
	full := `"listen":"0.0.0.0:8443","ca_key_file":"/etc/mimas/keys/node-ca.key","ca_cert_file":"/etc/mimas/node-ca.crt","server_names":["panel.example"]`
	load := func(control string) (Config, error) {
		body := fmt.Sprintf(`{"listen":"127.0.0.1:8080","database_url_file":%q,"authorization_lease_ttl":"6h","control":{%s}}`, secret, control)
		return Load(write(t, dir, "panel.json", body, 0o600))
	}
	cfg, err = load(full)
	if err != nil || cfg.Control == nil || cfg.Control.Listen != "0.0.0.0:8443" || len(cfg.Control.ServerNames) != 1 {
		t.Fatalf("full control block: %+v %v", cfg.Control, err)
	}
	for name, control := range map[string]string{
		"no listen":       strings.Replace(full, `"listen":"0.0.0.0:8443",`, "", 1),
		"bad listen":      strings.Replace(full, "0.0.0.0:8443", "8443", 1),
		"no key":          strings.Replace(full, `"ca_key_file":"/etc/mimas/keys/node-ca.key",`, "", 1),
		"no certificate":  strings.Replace(full, `"ca_cert_file":"/etc/mimas/node-ca.crt",`, "", 1),
		"no server names": strings.Replace(full, `["panel.example"]`, `[]`, 1),
		"empty name":      strings.Replace(full, `["panel.example"]`, `[""]`, 1),
		"unknown field":   full + `,"insecure":true`,
	} {
		if _, err := load(control); err == nil {
			t.Fatalf("%s accepted", name)
		}
	}
}

// testRecoveryKey is the text form of a fixed recovery public key.
var testRecoveryKey = epochadvance.FormatPublicKey(ed25519.NewKeyFromSeed(bytes.Repeat([]byte{5}, ed25519.SeedSize)).Public().(ed25519.PublicKey))

func withRecoveryKey(t *testing.T, keyFile string) string {
	t.Helper()
	dir := t.TempDir()
	secret := write(t, dir, "database-url", dsn+"\n", 0o600)
	body := fmt.Sprintf(`{"listen":"127.0.0.1:8080","database_url_file":%q,"authorization_lease_ttl":"1h","recovery_public_key_file":%q}`, secret, keyFile)
	return write(t, dir, "panel.json", body, 0o600)
}

// The recovery public key (ADR-0024 п. 4) is read from its own file; serve
// requires it (decision В9-1-а), the other commands read it when it is set.
func TestRecoveryPublicKeyFile(t *testing.T) {
	dir := t.TempDir()
	good := write(t, dir, "recovery.pub", testRecoveryKey+"\n", 0o644)
	cfg, err := Load(withRecoveryKey(t, good))
	if err != nil {
		t.Fatal(err)
	}
	if epochadvance.FormatPublicKey(cfg.RecoveryPublicKey) != testRecoveryKey {
		t.Fatalf("recovery key %x", cfg.RecoveryPublicKey)
	}
	// Not set: the settings load, the key is absent (serve refuses later).
	path, _ := valid(t, "1h")
	if cfg, err := Load(path); err != nil || cfg.RecoveryPublicKey != nil {
		t.Fatalf("without the setting: %v %x", err, cfg.RecoveryPublicKey)
	}
	bad := map[string]string{
		"missing file":    filepath.Join(dir, "none.pub"),
		"not a key":       write(t, dir, "garbage.pub", "hello\n", 0o644),
		"release key":     write(t, dir, "release.pub", "MCowBQYDK2VwAyEA"+strings.Repeat("A", 43)+"=\n", 0o644),
		"two keys":        write(t, dir, "two.pub", testRecoveryKey+"\n"+testRecoveryKey+"\n", 0o644),
		"too large":       write(t, dir, "large.pub", strings.Repeat("x", 4096), 0o644),
		"directory":       dir,
		"empty file name": "",
	}
	if runtime.GOOS != "windows" {
		// Whoever can rewrite the key can raise the epoch with their own key.
		bad["writable by others"] = write(t, dir, "open.pub", testRecoveryKey+"\n", 0o646)
		bad["writable by group"] = write(t, dir, "group.pub", testRecoveryKey+"\n", 0o664)
	}
	for name, file := range bad {
		path := withRecoveryKey(t, file)
		if name == "empty file name" {
			path = withRecoveryKey(t, "")
		}
		_, err := Load(path)
		if err == nil || !strings.Contains(err.Error(), "recovery_public_key_file") {
			t.Errorf("%s: %v", name, err)
		}
	}
	// Two refusals come before the file is read: its size and its kind.
	for file, want := range map[string]string{bad["too large"]: "too large", bad["directory"]: "not a regular file"} {
		if _, err := Load(withRecoveryKey(t, file)); err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("%s: %v", want, err)
		}
	}
	// Migrate reads the same settings and the same check applies.
	if _, err := LoadForMigrate(withRecoveryKey(t, bad["not a key"])); err == nil {
		t.Error("migrate accepted a bad recovery key file")
	}
}
