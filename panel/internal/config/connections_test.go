package config

import (
	"fmt"
	"testing"
)

// ADR-0026 п. 12: every listener holds a bounded number of connections; the
// bounds have defaults and can be changed in the settings.
func loadConnections(t *testing.T, top, control string) (Config, error) {
	t.Helper()
	dir := t.TempDir()
	secret := write(t, dir, "database-url", dsn+"\n", 0o600)
	controlBlock := ""
	if control != "-" {
		controlBlock = fmt.Sprintf(`,"control":{"listen":"0.0.0.0:8443","ca_key_file":"/k","ca_cert_file":"/c","server_names":["panel.example"]%s}`, control)
	}
	body := fmt.Sprintf(`{"listen":"127.0.0.1:8080","database_url_file":%q,"authorization_lease_ttl":"6h"%s%s}`, secret, top, controlBlock)
	return Load(write(t, dir, "panel.json", body, 0o600))
}

func TestConnectionLimitsHaveDefaults(t *testing.T) {
	cfg, err := loadConnections(t, "", "")
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Connections != (Connections{Max: DefaultMaxConnections}) {
		t.Fatalf("listen connections = %+v", cfg.Connections)
	}
	if cfg.Control.Connections() != (Connections{Max: DefaultControlMaxConnections}) {
		t.Fatalf("control connections = %+v", cfg.Control.Connections())
	}
	cfg, err = loadConnections(t, `,"max_connections":64,"max_connections_per_address":8`,
		`,"max_connections":2048,"max_connections_per_address":4`)
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Connections != (Connections{Max: 64, MaxPerAddress: 8}) ||
		cfg.Control.Connections() != (Connections{Max: 2048, MaxPerAddress: 4}) {
		t.Fatalf("configured connections = %+v, control %+v", cfg.Connections, cfg.Control.Connections())
	}
}

func TestConnectionLimitsAreBounded(t *testing.T) {
	for name, settings := range map[string]string{
		"zero":                   `,"max_connections":0`,
		"under the minimum":      `,"max_connections":15`,
		"over the maximum":       `,"max_connections":65537`,
		"negative per address":   `,"max_connections_per_address":-1`,
		"per address over total": `,"max_connections":64,"max_connections_per_address":65`,
	} {
		if _, err := loadConnections(t, settings, "-"); err == nil {
			t.Errorf("listen: %s accepted", name)
		}
		if _, err := loadConnections(t, "", settings); err == nil {
			t.Errorf("control: %s accepted", name)
		}
	}
	for _, edge := range []string{`,"max_connections":16`, `,"max_connections":65536,"max_connections_per_address":65536`} {
		if _, err := loadConnections(t, edge, edge); err != nil {
			t.Errorf("%s refused: %v", edge, err)
		}
	}
}
