package config

import (
	"fmt"
	"testing"
)

// ADR-0026 п. 12 (A2 step 10в-3): setup, login and the TOTP code steps are
// limited per client address; the limit has a default and bounds.
func TestLoginRateLimit(t *testing.T) {
	cfg, err := loadAdmin(t, "")
	if err != nil || cfg.LoginPerMinute != DefaultLoginPerMinute {
		t.Fatalf("default: %d %v", cfg.LoginPerMinute, err)
	}
	for _, edge := range []int{1, MaxLoginPerMinute} {
		cfg, err := loadAdmin(t, fmt.Sprintf(`,"rate_limits":{"login_per_minute":%d}`, edge))
		if err != nil || cfg.LoginPerMinute != edge {
			t.Fatalf("%d: %d %v", edge, cfg.LoginPerMinute, err)
		}
	}
	for _, bad := range []string{
		`,"rate_limits":{"login_per_minute":0}`,
		`,"rate_limits":{"login_per_minute":-1}`,
		fmt.Sprintf(`,"rate_limits":{"login_per_minute":%d}`, MaxLoginPerMinute+1),
		`,"rate_limits":{"login":10}`,
	} {
		if _, err := loadAdmin(t, bad); err == nil {
			t.Errorf("%s: accepted", bad)
		}
	}
}

// The bot's requests on `listen` are limited per API token and per client
// address; both have defaults and bounds.
func TestIntegrationRateLimits(t *testing.T) {
	cfg, err := loadAdmin(t, "")
	if err != nil || cfg.IntegrationTokenPerMinute != DefaultIntegrationTokenPerMinute ||
		cfg.IntegrationAddressPerMinute != DefaultIntegrationAddressPerMinute {
		t.Fatalf("defaults: %d %d %v", cfg.IntegrationTokenPerMinute, cfg.IntegrationAddressPerMinute, err)
	}
	cfg, err = loadAdmin(t, `,"rate_limits":{"integration_token_per_minute":1,"integration_address_per_minute":600000}`)
	if err != nil || cfg.IntegrationTokenPerMinute != 1 || cfg.IntegrationAddressPerMinute != MaxIntegrationPerMinute {
		t.Fatalf("edges: %d %d %v", cfg.IntegrationTokenPerMinute, cfg.IntegrationAddressPerMinute, err)
	}
	// Setting one leaves the other at its default.
	cfg, err = loadAdmin(t, `,"rate_limits":{"login_per_minute":5}`)
	if err != nil || cfg.IntegrationTokenPerMinute != DefaultIntegrationTokenPerMinute {
		t.Fatalf("login only: %d %v", cfg.IntegrationTokenPerMinute, err)
	}
	for _, bad := range []string{
		`,"rate_limits":{"integration_token_per_minute":0}`,
		`,"rate_limits":{"integration_address_per_minute":0}`,
		`,"rate_limits":{"integration_token_per_minute":600001}`,
		`,"rate_limits":{"integration_address_per_minute":-5}`,
	} {
		if _, err := loadAdmin(t, bad); err == nil {
			t.Errorf("%s: accepted", bad)
		}
	}
}
