package config

import (
	"fmt"
	"strings"
	"testing"
)

// ADR-0026 п. 1 (A2 step 10б): the administrator's own listener is HTTPS on
// loopback under the admin hostname; its origin follows from the settings.
func loadAdmin(t *testing.T, top string) (Config, error) {
	t.Helper()
	dir := t.TempDir()
	secret := write(t, dir, "database-url", dsn+"\n", 0o600)
	body := fmt.Sprintf(`{"listen":"127.0.0.1:8080","database_url_file":%q,"authorization_lease_ttl":"6h"%s}`, secret, top)
	return Load(write(t, dir, "panel.json", body, 0o600))
}

func adminBlock(fields string) string {
	return `,"admin":{"hostname":"admin.example.com","tunnel_listen":"127.0.0.1:8443","tls_cert_file":"/etc/mimas/admin.crt","tls_key_file":"/etc/mimas/admin.key"` + fields + `}`
}

func TestAdminSettingsAreOptionalAndHaveDefaults(t *testing.T) {
	cfg, err := loadAdmin(t, "")
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Admin != nil {
		t.Fatalf("admin without a block: %+v", cfg.Admin)
	}
	cfg, err = loadAdmin(t, adminBlock(""))
	if err != nil {
		t.Fatal(err)
	}
	a := cfg.Admin
	if a == nil || a.Hostname != "admin.example.com" || a.TunnelListen != "127.0.0.1:8443" ||
		a.TLSCertFile != "/etc/mimas/admin.crt" || a.TLSKeyFile != "/etc/mimas/admin.key" {
		t.Fatalf("admin = %+v", a)
	}
	if a.Connections() != (Connections{Max: DefaultAdminMaxConnections, MaxPerAddress: DefaultAdminMaxPerAddress}) {
		t.Fatalf("admin connections = %+v", a.Connections())
	}
	if a.Origin() != "https://admin.example.com:8443" {
		t.Fatalf("origin = %q", a.Origin())
	}
	cfg, err = loadAdmin(t, `,"admin":{"hostname":"admin.example.com","tunnel_listen":"[::1]:443","tls_cert_file":"/c","tls_key_file":"/k","max_connections":32}`)
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Admin.Origin() != "https://admin.example.com" || cfg.Admin.Connections() != (Connections{Max: 32, MaxPerAddress: DefaultAdminMaxPerAddress}) {
		t.Fatalf("origin %q connections %+v", cfg.Admin.Origin(), cfg.Admin.Connections())
	}
}

func TestAdminSettingsAreChecked(t *testing.T) {
	block := func(hostname, listen string) string {
		return fmt.Sprintf(`,"admin":{"hostname":%q,"tunnel_listen":%q,"tls_cert_file":"/c","tls_key_file":"/k"}`, hostname, listen)
	}
	for name, settings := range map[string]string{
		"an external tunnel address": block("admin.example.com", "0.0.0.0:8443"),
		"a public tunnel address":    block("admin.example.com", "203.0.113.5:8443"),
		"a tunnel name, not an IP":   block("admin.example.com", "localhost:8443"),
		"no tunnel port":             block("admin.example.com", "127.0.0.1"),
		"tunnel port 0":              block("admin.example.com", "127.0.0.1:0"),
		// Issue #69: the browser writes 08443 as 8443, and the Host check
		// must expect what the browser sends.
		"tunnel port with a zero": block("admin.example.com", "127.0.0.1:08443"),
		"no hostname":             block("", "127.0.0.1:8443"),
		"an upper-case hostname":  block("Admin.example.com", "127.0.0.1:8443"),
		"a hostname with a port":  block("admin.example.com:8443", "127.0.0.1:8443"),
		"an IP for a hostname":    block("127.0.0.1", "127.0.0.1:8443"),
		"a trailing dot":          block("admin.example.com.", "127.0.0.1:8443"),
		"an empty label":          block("admin..example.com", "127.0.0.1:8443"),
		"a label starting with -": block("-admin.example.com", "127.0.0.1:8443"),
		"an underscore":           block("admin_1.example.com", "127.0.0.1:8443"),
		"a too long label":        block(strings.Repeat("a", 64)+".example.com", "127.0.0.1:8443"),
		"no certificate":          `,"admin":{"hostname":"admin.example.com","tunnel_listen":"127.0.0.1:8443","tls_key_file":"/k"}`,
		"no key":                  `,"admin":{"hostname":"admin.example.com","tunnel_listen":"127.0.0.1:8443","tls_cert_file":"/c"}`,
		"too few connections":     adminBlock(`,"max_connections":15`),
		"an unknown field":        adminBlock(`,"allowed_hosts":[]`),
		// The admin origin follows from admin.hostname; a second list of
		// origins would be a second way in (ADR-0026 п. 1).
		"web_origins next to admin": adminBlock("") + `,"web_origins":["https://admin.example.com:8443"]`,
	} {
		if _, err := loadAdmin(t, settings); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
	for _, edge := range []string{
		block("a.b", "127.0.0.1:1"),
		block("mimas-admin.localhost", "127.0.0.2:65535"),
		block(strings.Repeat("a", 63)+".example.com", "[::1]:8443"),
	} {
		if _, err := loadAdmin(t, edge); err != nil {
			t.Errorf("%s: %v", edge, err)
		}
	}
}
