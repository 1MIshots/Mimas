package config

import (
	"fmt"
	"net/netip"
	"strings"
	"testing"
)

// ADR-0026 п. 1, 5 (A2 step 10в): the direct admin way is optional; it needs
// a non-empty admin.allowed_ips, and its origin follows from its port.
func directBlock(fields string) string {
	return adminBlock(`,"https_listen":"0.0.0.0:443","allowed_ips":["203.0.113.7","2001:db8::/48"]` + fields)
}

func TestTheDirectAdminWayIsOptional(t *testing.T) {
	cfg, err := loadAdmin(t, adminBlock(""))
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Admin.HTTPSListen != "" || cfg.Admin.AllowedPrefixes() != nil {
		t.Fatalf("admin without the direct way: %+v", cfg.Admin)
	}
	cfg, err = loadAdmin(t, directBlock(""))
	if err != nil {
		t.Fatal(err)
	}
	want := []netip.Prefix{netip.MustParsePrefix("203.0.113.7/32"), netip.MustParsePrefix("2001:db8::/48")}
	if fmt.Sprint(cfg.Admin.AllowedPrefixes()) != fmt.Sprint(want) {
		t.Fatalf("allowed = %v, want %v", cfg.Admin.AllowedPrefixes(), want)
	}
	if cfg.Admin.HTTPSOrigin() != "https://admin.example.com" || cfg.Admin.Origin() != "https://admin.example.com:8443" {
		t.Fatalf("origins %q %q", cfg.Admin.HTTPSOrigin(), cfg.Admin.Origin())
	}
	cfg, err = loadAdmin(t, adminBlock(`,"https_listen":"[2001:db8::1]:9443","allowed_ips":["::ffff:198.51.100.0/120"]`))
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Admin.HTTPSOrigin() != "https://admin.example.com:9443" ||
		fmt.Sprint(cfg.Admin.AllowedPrefixes()) != "[198.51.100.0/24]" {
		t.Fatalf("origin %q allowed %v", cfg.Admin.HTTPSOrigin(), cfg.Admin.AllowedPrefixes())
	}
}

// One browser needs a few connections; the direct way bounds each address
// by default (16), the tunnel does not (every tunnel connection comes from
// the loopback address).
func TestTheAdminBlockBoundsConnectionsPerAddress(t *testing.T) {
	cfg, err := loadAdmin(t, directBlock(""))
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Admin.Connections() != (Connections{Max: DefaultAdminMaxConnections, MaxPerAddress: DefaultAdminMaxPerAddress}) {
		t.Fatalf("admin connections = %+v", cfg.Admin.Connections())
	}
	cfg, err = loadAdmin(t, directBlock(`,"max_connections":128,"max_connections_per_address":0`))
	if err != nil {
		t.Fatal(err)
	}
	if cfg.Admin.Connections() != (Connections{Max: 128}) {
		t.Fatalf("admin connections = %+v", cfg.Admin.Connections())
	}
}

func TestTheDirectAdminWayIsChecked(t *testing.T) {
	many := make([]string, 65)
	for i := range many {
		many[i] = fmt.Sprintf(`"203.0.113.%d"`, i)
	}
	for name, settings := range map[string]string{
		"no allowed_ips":                 adminBlock(`,"https_listen":"0.0.0.0:443"`),
		"an empty allowed_ips":           adminBlock(`,"https_listen":"0.0.0.0:443","allowed_ips":[]`),
		"allowed_ips without the way":    adminBlock(`,"allowed_ips":["203.0.113.7"]`),
		"every IPv4 address":             adminBlock(`,"https_listen":"0.0.0.0:443","allowed_ips":["0.0.0.0/0"]`),
		"every IPv6 address":             adminBlock(`,"https_listen":"0.0.0.0:443","allowed_ips":["::/0"]`),
		"a name":                         adminBlock(`,"https_listen":"0.0.0.0:443","allowed_ips":["office.example.com"]`),
		"host bits after the prefix":     adminBlock(`,"https_listen":"0.0.0.0:443","allowed_ips":["203.0.113.7/24"]`),
		"an IPv6 zone":                   adminBlock(`,"https_listen":"0.0.0.0:443","allowed_ips":["fe80::1%eth0"]`),
		"too many entries":               adminBlock(`,"https_listen":"0.0.0.0:443","allowed_ips":[` + strings.Join(many, ",") + `]`),
		"no port":                        adminBlock(`,"https_listen":"0.0.0.0","allowed_ips":["203.0.113.7"]`),
		"a port with a zero (issue #69)": adminBlock(`,"https_listen":"0.0.0.0:0443","allowed_ips":["203.0.113.7"]`),
		"the same address as the tunnel": adminBlock(`,"https_listen":"127.0.0.1:8443","allowed_ips":["127.0.0.1"]`),
	} {
		if _, err := loadAdmin(t, settings); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}
