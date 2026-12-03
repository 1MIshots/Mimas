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
