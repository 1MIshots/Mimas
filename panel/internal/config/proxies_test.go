package config

import (
	"fmt"
	"strings"
	"testing"
)

// ADR-0026 п. 6–7 (A2 step 10в-2): trusted_proxies say whose
// X-Forwarded-For counts on `listen`; integration.allowed_ips bound the
// addresses of the bot's panel. Both are short lists of addresses or CIDR
// prefixes; an empty integration list leaves the address unrestricted.
func TestProxiesAndIntegrationAddresses(t *testing.T) {
	cfg, err := loadAdmin(t, adminBlock(""))
	if err != nil {
		t.Fatal(err)
	}
	if cfg.TrustedProxies() != nil || cfg.IntegrationAllowed() != nil {
		t.Fatalf("defaults: proxies %v integration %v", cfg.TrustedProxies(), cfg.IntegrationAllowed())
	}
	cfg, err = loadAdmin(t, adminBlock("")+`,"trusted_proxies":["127.0.0.1","::1"],"integration":{"allowed_ips":["203.0.113.0/24","::ffff:198.51.100.7"]}`)
	if err != nil {
		t.Fatal(err)
	}
	if fmt.Sprint(cfg.TrustedProxies()) != "[127.0.0.1/32 ::1/128]" ||
		fmt.Sprint(cfg.IntegrationAllowed()) != "[203.0.113.0/24 198.51.100.7/32]" {
		t.Fatalf("proxies %v integration %v", cfg.TrustedProxies(), cfg.IntegrationAllowed())
	}
	// An empty integration list: not restricted (ADR-0026 п. 6).
	cfg, err = loadAdmin(t, adminBlock("")+`,"integration":{"allowed_ips":[]}`)
	if err != nil || cfg.IntegrationAllowed() != nil {
		t.Fatalf("empty integration list: %v %v", cfg.IntegrationAllowed(), err)
	}
	// trusted_proxies work without an admin block too (A1: one listener).
	if cfg, err = loadAdmin(t, `,"trusted_proxies":["10.0.0.0/8"]`); err != nil || fmt.Sprint(cfg.TrustedProxies()) != "[10.0.0.0/8]" {
		t.Fatalf("proxies without admin: %v %v", cfg.TrustedProxies(), err)
	}
}

func TestProxiesAndIntegrationAddressesAreChecked(t *testing.T) {
	many := make([]string, 65)
	for i := range many {
		many[i] = fmt.Sprintf(`"10.0.0.%d"`, i)
	}
	for name, settings := range map[string]string{
		"a proxy for every address":    adminBlock("") + `,"trusted_proxies":["0.0.0.0/0"]`,
		"a proxy name":                 adminBlock("") + `,"trusted_proxies":["nginx"]`,
		"too many proxies":             adminBlock("") + `,"trusted_proxies":[` + strings.Join(many, ",") + `]`,
		"every bot address":            adminBlock("") + `,"integration":{"allowed_ips":["::/0"]}`,
		"a bot address with host bits": adminBlock("") + `,"integration":{"allowed_ips":["203.0.113.7/24"]}`,
		"too many bot addresses":       adminBlock("") + `,"integration":{"allowed_ips":[` + strings.Join(many, ",") + `]}`,
		"an unknown integration field": adminBlock("") + `,"integration":{"allowed":[]}`,
		// Without an admin block `listen` serves the administrator too; the
		// bot's list would cut the administrator off (ADR-0026 п. 6).
		"integration without admin": `,"integration":{"allowed_ips":["203.0.113.7"]}`,
	} {
		if _, err := loadAdmin(t, settings); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}
