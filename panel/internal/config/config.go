// Package config loads the Mimas Panel settings file.
//
// The database URL contains credentials, so it is read from a separate file
// that must be private to the service user; it is never part of the settings
// JSON, an environment variable or a command-line argument (ADR-0003 rule for
// secrets) and is never printed. ADR-0025: `serve` connects as the
// application role (database_url_file) and never reads the owner's file;
// `migrate` connects as the owner of the schema (migrate_database_url_file)
// and does not need the application's file. The AuthorizationLease TTL is a required
// parameter without a default: its value for a release is chosen only after
// the recovery measurements of ADR-0013.
package config

import (
	"bytes"
	"crypto/ed25519"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/netip"
	"os"
	"runtime"
	"strconv"
	"strings"
	"time"

	"github.com/1mishots/mimas/panel/internal/epochadvance"
)

const (
	// MinAuthorizationLeaseTTL and MaxAuthorizationLeaseTTL bound the accepted
	// value; MaxAuthorizationLeaseTTL matches the node limit (ADR-0013).
	MinAuthorizationLeaseTTL = time.Minute
	MaxAuthorizationLeaseTTL = 7 * 24 * time.Hour
	DefaultShutdownTimeout   = 10 * time.Second
	maxSettingsBytes         = 1 << 16
	// Audit retention (ADR-0025, owner 2026-12-02): a year by default,
	// never under 90 days (the database function keeps that floor too).
	DefaultAuditRetentionDays = 365
	MinAuditRetentionDays     = 90
	MaxAuditRetentionDays     = 3650
	// Connection limits (ADR-0026 п. 12, owner 2026-12-03): a flood of
	// connections must not use up the memory of a small server. Measured in
	// panel/FLOOD-REPORT.md: about 90 KiB per connection that sends large
	// headers, so the default of `listen` stays under 50 MiB.
	DefaultMaxConnections        = 512
	DefaultControlMaxConnections = 1024 // one long-lived connection per node
	DefaultAdminMaxConnections   = 64   // one administrator's browser through a tunnel
	// DefaultAdminMaxPerAddress bounds one address on the direct admin way;
	// a browser needs a few connections. The tunnel has no per-address bound:
	// every tunnel connection comes from the loopback address.
	DefaultAdminMaxPerAddress = 16
	// MaxAllowedIPs bounds admin.allowed_ips: it is a short list of the
	// administrator's own addresses, checked on every connection.
	MaxAllowedIPs     = 64
	MinMaxConnections = 16
	MaxMaxConnections = 65536
)

// Connections bound the connections one listener holds at once.
// MaxPerAddress 0 turns the per-address bound off (the default: behind a
// proxy every connection of `listen` comes from the proxy's address).
type Connections struct {
	Max           int
	MaxPerAddress int
}

// Config is the validated panel configuration.
type Config struct {
	KEKFile string
	// RecoveryPublicKey verifies EpochAdvance after a restore (ADR-0024
	// п. 4); every node receives it when it enrolls. nil when the setting is
	// absent: serve refuses to start then (decision В9-1-а).
	RecoveryPublicKey     ed25519.PublicKey
	Listen                string
	AuthorizationLeaseTTL time.Duration
	ShutdownTimeout       time.Duration
	Connections           Connections // of `listen`
	Control               *Control    // nil: no node control endpoint
	Admin                 *Admin      // nil: the admin routes stay on `listen` (A1)
	Backup                *Backup     // nil: backup has not been configured
	AuditRetentionDays    int
	// LoginPerMinute bounds setup, login and the TOTP code steps for each
	// client address on each listener that serves them (ADR-0026 п. 12).
	LoginPerMinute int
	// IntegrationTokenPerMinute and IntegrationAddressPerMinute bound the
	// requests to `listen` for each API token and each client address
	// (ADR-0026 п. 12).
	IntegrationTokenPerMinute   int
	IntegrationAddressPerMinute int
	// WebOrigins are the admin UI origins for browser sessions (ADR-0023);
	// the API validates them when serve starts. Empty: no cookie sessions.
	WebOrigins         []string
	trustedProxies     []netip.Prefix
	integrationAllowed []netip.Prefix
	databaseURL        secret // the application role (serve)
	migrateDatabaseURL secret // the owner of the schema (migrate)
}

// Control configures the node control endpoint (ADR-0019). The CA key file
// holds a secret; only its path is part of the settings.
type Control struct {
	Listen      string   `json:"listen"`
	CAKeyFile   string   `json:"ca_key_file"`
	CACertFile  string   `json:"ca_cert_file"`
	ServerNames []string `json:"server_names"`
	// Connection limits of the control listener; parsing fills the defaults.
	MaxConnections           *int `json:"max_connections,omitempty"`
	MaxConnectionsPerAddress *int `json:"max_connections_per_address,omitempty"`
}

// Connections returns the connection limits of the control listener.
func (c Control) Connections() Connections {
	limits := Connections{}
	if c.MaxConnections != nil {
		limits.Max = *c.MaxConnections
	}
	if c.MaxConnectionsPerAddress != nil {
		limits.MaxPerAddress = *c.MaxConnectionsPerAddress
	}
	return limits
}

// Admin configures the administrator's own listener (ADR-0026 п. 1): HTTPS
// on a loopback address under the admin hostname, reached through an SSH
// tunnel. The admin routes leave `listen` then; the key file holds a secret,
// only its path is part of the settings.
type Admin struct {
	Hostname     string `json:"hostname"`
	TunnelListen string `json:"tunnel_listen"`
	TLSCertFile  string `json:"tls_cert_file"`
	TLSKeyFile   string `json:"tls_key_file"`
	// HTTPSListen is the optional direct way (ADR-0026 п. 1, 5): an external
	// address with the same certificate, open only to AllowedIPs (single
	// addresses or CIDR prefixes). The tunnel stays whatever is set here.
	HTTPSListen string   `json:"https_listen,omitempty"`
	AllowedIPs  []string `json:"allowed_ips,omitempty"`
	allowed     []netip.Prefix
	// Connection limits of each admin listener; parsing fills the defaults.
	// The per-address bound applies to the direct way only.
	MaxConnections           *int `json:"max_connections,omitempty"`
	MaxConnectionsPerAddress *int `json:"max_connections_per_address,omitempty"`
}

// Origin is the address of the admin UI in the browser:
// https://<hostname>:<tunnel port>, without the port when it is 443. The SSH
// tunnel forwards the same port on the administrator's computer.
func (a Admin) Origin() string { return a.origin(a.TunnelListen) }

// HTTPSOrigin is the address of the admin UI on the direct way:
// https://<hostname>, with the port of https_listen unless it is 443.
func (a Admin) HTTPSOrigin() string { return a.origin(a.HTTPSListen) }

func (a Admin) origin(listen string) string {
	_, port, _ := net.SplitHostPort(listen)
	if port == "443" {
		return "https://" + a.Hostname
	}
	return "https://" + net.JoinHostPort(a.Hostname, port)
}

// AllowedPrefixes returns admin.allowed_ips as prefixes (a single address is
// a /32 or /128 prefix); nil without the direct way.
func (a Admin) AllowedPrefixes() []netip.Prefix { return a.allowed }

// Connections returns the connection limits of the admin listener.
func (a Admin) Connections() Connections {
	limits := Connections{}
	if a.MaxConnections != nil {
		limits.Max = *a.MaxConnections
	}
	if a.MaxConnectionsPerAddress != nil {
		limits.MaxPerAddress = *a.MaxConnectionsPerAddress
	}
	return limits
}

// Integration configures the bot's side of `listen` (ADR-0026 п. 6).
type Integration struct {
	// AllowedIPs bound the client addresses of the integration routes; empty
	// leaves them unrestricted (a token is required either way).
	AllowedIPs []string `json:"allowed_ips"`
}

// Bounds of rate_limits.login_per_minute: enough for a person who mistypes
// and retries, far below a password guesser's pace.
const (
	DefaultLoginPerMinute = 10
	MaxLoginPerMinute     = 600
)

// Defaults of the bot's rates on `listen`: well above a bot's sync (50 a
// second for one token), low enough that a flood stays a trickle of
// database work. A whole proxy counts as one address without
// trusted_proxies.
const (
	DefaultIntegrationTokenPerMinute   = 3000
	DefaultIntegrationAddressPerMinute = 6000
	MaxIntegrationPerMinute            = 600000
)

// rateSettings is the rate_limits block (ADR-0026 п. 12).
type rateSettings struct {
	LoginPerMinute              *int `json:"login_per_minute"`
	IntegrationTokenPerMinute   *int `json:"integration_token_per_minute"`
	IntegrationAddressPerMinute *int `json:"integration_address_per_minute"`
}

// integrationRate applies the default and the bounds of one of the bot's
// rates.
func integrationRate(name string, value *int, fallback int) (int, error) {
	if value == nil {
		return fallback, nil
	}
	if *value < 1 || *value > MaxIntegrationPerMinute {
		return 0, fmt.Errorf("settings: rate_limits.%s must be between 1 and %d", name, MaxIntegrationPerMinute)
	}
	return *value, nil
}

// TrustedProxies are the proxies (Nginx) whose X-Forwarded-For names the
// client on `listen` (ADR-0026 п. 7); nil: no proxy is trusted.
func (c Config) TrustedProxies() []netip.Prefix { return c.trustedProxies }

// IntegrationAllowed are the client addresses the integration routes
// accept; nil: not restricted.
func (c Config) IntegrationAllowed() []netip.Prefix { return c.integrationAllowed }

// Backup has only public age recipients; decryption identities stay off-panel.
// Serve accepts an incomplete recipient list so an operator can still log in
// and configure backups. The backup command enforces two distinct recipients.
type Backup struct {
	Directory     string   `json:"directory"`
	Recipients    []string `json:"recipients"`
	RetentionDays int      `json:"retention_days,omitempty"`
}

func (Backup) String() string   { return "[backup settings redacted]" }
func (Backup) GoString() string { return "[backup settings redacted]" }

// secret keeps a credential out of every fmt verb.
type secret string

func (secret) String() string   { return "[redacted]" }
func (secret) GoString() string { return "[redacted]" }

// DatabaseURL returns the application role's connection string (Load).
func (c Config) DatabaseURL() string { return string(c.databaseURL) }

// MigrateDatabaseURL returns the schema owner's connection string
// (LoadForMigrate).
func (c Config) MigrateDatabaseURL() string { return string(c.migrateDatabaseURL) }

// fmt prints unexported fields by reflection and ignores their methods, so
// Config itself must redact (found by TestTheDatabaseURLNeverAppears...).
func (c Config) String() string {
	return fmt.Sprintf("{Listen:%s AuthorizationLeaseTTL:%s ShutdownTimeout:%s AuditRetentionDays:%d DatabaseURL:[redacted] MigrateDatabaseURL:[redacted]}",
		c.Listen, c.AuthorizationLeaseTTL, c.ShutdownTimeout, c.AuditRetentionDays)
}

// GoString redacts %#v as well; it does not reuse String, so each verb is
// guarded on its own (and each guard is mutation-tested).
func (c Config) GoString() string {
	return fmt.Sprintf("config.Config{Listen:%q, AuthorizationLeaseTTL:%d, ShutdownTimeout:%d, AuditRetentionDays:%d, DatabaseURL:\"[redacted]\", MigrateDatabaseURL:\"[redacted]\"}",
		c.Listen, c.AuthorizationLeaseTTL, c.ShutdownTimeout, c.AuditRetentionDays)
}

type settings struct {
	KEKFile               string        `json:"kek_file"`
	RecoveryPublicKeyFile *string       `json:"recovery_public_key_file"`
	Listen                string        `json:"listen"`
	DatabaseURLFile       string        `json:"database_url_file"`
	MigrateURLFile        string        `json:"migrate_database_url_file"`
	AuthorizationLeaseTTL string        `json:"authorization_lease_ttl"`
	AuditRetentionDays    *int          `json:"audit_retention_days"`
	ShutdownTimeout       string        `json:"shutdown_timeout"`
	Control               *Control      `json:"control"`
	Admin                 *Admin        `json:"admin"`
	TrustedProxies        []string      `json:"trusted_proxies"`
	Integration           *Integration  `json:"integration"`
	RateLimits            *rateSettings `json:"rate_limits"`
	Backup                *Backup       `json:"backup"`
	WebOrigins            []string      `json:"web_origins"`
	MaxConnections        *int          `json:"max_connections"`
	MaxConnectionsPerAddr *int          `json:"max_connections_per_address"`
}

// Load reads the settings for `serve` and the other commands that work as
// the application role: it reads database_url_file and never the owner's file.
func Load(path string) (Config, error) {
	cfg, s, err := parse(path)
	if err != nil {
		return Config{}, err
	}
	url, err := readPrivate(s.DatabaseURLFile)
	if err != nil {
		return Config{}, fmt.Errorf("settings: database_url_file: %w", err)
	}
	cfg.databaseURL = secret(url)
	return cfg, nil
}

// LoadForMigrate reads the settings for `migrate`: it reads only
// migrate_database_url_file, the schema owner's connection string.
func LoadForMigrate(path string) (Config, error) {
	cfg, s, err := parse(path)
	if err != nil {
		return Config{}, err
	}
	if s.MigrateURLFile == "" {
		return Config{}, errors.New("settings: migrate_database_url_file is required for migrate (the schema owner, ADR-0025)")
	}
	url, err := readPrivate(s.MigrateURLFile)
	if err != nil {
		return Config{}, fmt.Errorf("settings: migrate_database_url_file: %w", err)
	}
	cfg.migrateDatabaseURL = secret(url)
	return cfg, nil
}

// parse reads and validates the settings file without reading any secret.
func parse(path string) (Config, settings, error) {
	cfg, s, err := parseSettings(path)
	if err != nil {
		return Config{}, settings{}, err
	}
	if s.MigrateURLFile != "" && s.MigrateURLFile == s.DatabaseURLFile {
		return Config{}, settings{}, errors.New("settings: migrate_database_url_file and database_url_file must be different files (two roles, ADR-0025)")
	}
	cfg.AuditRetentionDays = DefaultAuditRetentionDays
	if s.AuditRetentionDays != nil {
		days := *s.AuditRetentionDays
		if days < MinAuditRetentionDays || days > MaxAuditRetentionDays {
			return Config{}, settings{}, fmt.Errorf("settings: audit_retention_days must be between %d and %d",
				MinAuditRetentionDays, MaxAuditRetentionDays)
		}
		cfg.AuditRetentionDays = days
	}
	return cfg, s, nil
}

func parseSettings(path string) (Config, settings, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return Config{}, settings{}, fmt.Errorf("read settings: %w", err)
	}
	if len(data) > maxSettingsBytes {
		return Config{}, settings{}, errors.New("settings file is too large")
	}
	var s settings
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&s); err != nil {
		return Config{}, settings{}, fmt.Errorf("settings: %w", err)
	}
	var trailing any
	if err := decoder.Decode(&trailing); err != io.EOF {
		return Config{}, settings{}, errors.New("settings: trailing data after the JSON object")
	}
	cfg := Config{Listen: s.Listen, ShutdownTimeout: DefaultShutdownTimeout, KEKFile: s.KEKFile, WebOrigins: s.WebOrigins}
	if err := validateListen(s.Listen); err != nil {
		return Config{}, settings{}, err
	}
	connections, err := connectionLimits(s.MaxConnections, s.MaxConnectionsPerAddr, DefaultMaxConnections)
	if err != nil {
		return Config{}, settings{}, fmt.Errorf("settings: %w", err)
	}
	cfg.Connections = connections
	if s.AuthorizationLeaseTTL == "" {
		return Config{}, settings{}, errors.New("settings: authorization_lease_ttl is required (no default; ADR-0013)")
	}
	ttl, err := time.ParseDuration(s.AuthorizationLeaseTTL)
	if err != nil {
		return Config{}, settings{}, fmt.Errorf("settings: authorization_lease_ttl: %w", err)
	}
	if ttl < MinAuthorizationLeaseTTL || ttl > MaxAuthorizationLeaseTTL {
		return Config{}, settings{}, fmt.Errorf("settings: authorization_lease_ttl must be between %v and %v",
			MinAuthorizationLeaseTTL, MaxAuthorizationLeaseTTL)
	}
	cfg.AuthorizationLeaseTTL = ttl
	if s.ShutdownTimeout != "" {
		timeout, err := time.ParseDuration(s.ShutdownTimeout)
		if err != nil || timeout <= 0 || timeout > 5*time.Minute {
			return Config{}, settings{}, errors.New("settings: shutdown_timeout must be a positive duration up to 5m")
		}
		cfg.ShutdownTimeout = timeout
	}
	if s.Control != nil {
		if err := validateControl(*s.Control); err != nil {
			return Config{}, settings{}, err
		}
		limits, err := connectionLimits(s.Control.MaxConnections, s.Control.MaxConnectionsPerAddress, DefaultControlMaxConnections)
		if err != nil {
			return Config{}, settings{}, fmt.Errorf("settings: control: %w", err)
		}
		s.Control.MaxConnections, s.Control.MaxConnectionsPerAddress = &limits.Max, &limits.MaxPerAddress
		cfg.Control = s.Control
	}
	if s.Admin != nil {
		if err := validateAdmin(*s.Admin); err != nil {
			return Config{}, settings{}, err
		}
		allowed, err := allowedPrefixes(*s.Admin)
		if err != nil {
			return Config{}, settings{}, err
		}
		s.Admin.allowed = allowed
		if len(s.WebOrigins) != 0 {
			return Config{}, settings{}, errors.New("settings: web_origins must be empty with an admin block: the admin origin follows from admin.hostname (ADR-0026)")
		}
		perAddress := s.Admin.MaxConnectionsPerAddress
		if perAddress == nil {
			byDefault := DefaultAdminMaxPerAddress
			perAddress = &byDefault
		}
		limits, err := connectionLimits(s.Admin.MaxConnections, perAddress, DefaultAdminMaxConnections)
		if err != nil {
			return Config{}, settings{}, fmt.Errorf("settings: admin: %w", err)
		}
		s.Admin.MaxConnections, s.Admin.MaxConnectionsPerAddress = &limits.Max, &limits.MaxPerAddress
		cfg.Admin = s.Admin
	}
	proxies, err := prefixList("trusted_proxies", s.TrustedProxies)
	if err != nil {
		return Config{}, settings{}, err
	}
	cfg.trustedProxies = proxies
	cfg.LoginPerMinute = DefaultLoginPerMinute
	if s.RateLimits != nil && s.RateLimits.LoginPerMinute != nil {
		cfg.LoginPerMinute = *s.RateLimits.LoginPerMinute
	}
	if cfg.LoginPerMinute < 1 || cfg.LoginPerMinute > MaxLoginPerMinute {
		return Config{}, settings{}, fmt.Errorf("settings: rate_limits.login_per_minute must be between 1 and %d", MaxLoginPerMinute)
	}
	var rates rateSettings
	if s.RateLimits != nil {
		rates = *s.RateLimits
	}
	tokenRate, err := integrationRate("integration_token_per_minute", rates.IntegrationTokenPerMinute, DefaultIntegrationTokenPerMinute)
	if err != nil {
		return Config{}, settings{}, err
	}
	addressRate, err := integrationRate("integration_address_per_minute", rates.IntegrationAddressPerMinute, DefaultIntegrationAddressPerMinute)
	if err != nil {
		return Config{}, settings{}, err
	}
	cfg.IntegrationTokenPerMinute, cfg.IntegrationAddressPerMinute = tokenRate, addressRate
	if s.Integration != nil {
		// Without an admin block `listen` serves the administrator too, and
		// the bot's list would cut the administrator off.
		if s.Admin == nil {
			return Config{}, settings{}, errors.New("settings: integration needs an admin block (ADR-0026 п. 6)")
		}
		allowed, err := prefixList("integration.allowed_ips", s.Integration.AllowedIPs)
		if err != nil {
			return Config{}, settings{}, err
		}
		cfg.integrationAllowed = allowed
	}
	if s.RecoveryPublicKeyFile != nil {
		key, err := readRecoveryKey(*s.RecoveryPublicKeyFile)
		if err != nil {
			return Config{}, settings{}, fmt.Errorf("settings: recovery_public_key_file: %w", err)
		}
		cfg.RecoveryPublicKey = key
	}
	if s.Backup != nil {
		if s.Backup.RetentionDays == 0 {
			s.Backup.RetentionDays = 7
		}
		if s.Backup.RetentionDays < 7 || s.Backup.RetentionDays > 3650 {
			return Config{}, settings{}, errors.New("settings: backup.retention_days must be between 7 and 3650")
		}
		cfg.Backup = s.Backup
	}
	return cfg, s, nil
}

func validateListen(listen string) error {
	host, port, err := net.SplitHostPort(listen)
	if err != nil || host == "" {
		return errors.New("settings: listen must be an explicit host:port")
	}
	number, err := strconv.Atoi(port)
	if err != nil || number < 1 || number > 65535 {
		return errors.New("settings: listen port must be 1-65535")
	}
	// The port is also part of the admin address the browser sends, and a
	// browser writes 0443 as 443 (issue #69): only the plain form.
	if strconv.Itoa(number) != port {
		return errors.New("settings: listen port must be a plain number without leading zeros or a sign")
	}
	return nil
}

// connectionLimits applies the default and checks the bounds of one
// listener's connection limits.
func connectionLimits(maxConns, perAddress *int, defaultMax int) (Connections, error) {
	limits := Connections{Max: defaultMax}
	if maxConns != nil {
		limits.Max = *maxConns
	}
	if perAddress != nil {
		limits.MaxPerAddress = *perAddress
	}
	if limits.Max < MinMaxConnections || limits.Max > MaxMaxConnections {
		return Connections{}, fmt.Errorf("max_connections must be between %d and %d", MinMaxConnections, MaxMaxConnections)
	}
	if limits.MaxPerAddress < 0 || limits.MaxPerAddress > limits.Max {
		return Connections{}, errors.New("max_connections_per_address must be between 0 (off) and max_connections")
	}
	return limits, nil
}

func validateControl(c Control) error {
	if err := validateListen(c.Listen); err != nil {
		return fmt.Errorf("control: %w", err)
	}
	if c.CAKeyFile == "" || c.CACertFile == "" {
		return errors.New("settings: control: ca_key_file and ca_cert_file are required")
	}
	if len(c.ServerNames) == 0 || len(c.ServerNames) > 16 {
		return errors.New("settings: control: server_names must list 1-16 names")
	}
	for _, name := range c.ServerNames {
		if name == "" || len(name) > 253 {
			return errors.New("settings: control: server names must be non-empty")
		}
	}
	return nil
}

// validateAdmin: the tunnel address is a loopback IP with an explicit port,
// so the admin listener is never reachable from outside by a setting; the
// hostname is a lower-case DNS name (the browser's cookie and the Host check
// are bound to it).
func validateAdmin(a Admin) error {
	if err := validateListen(a.TunnelListen); err != nil {
		return fmt.Errorf("admin: tunnel_listen: %w", err)
	}
	host, _, _ := net.SplitHostPort(a.TunnelListen)
	if ip := net.ParseIP(host); ip == nil || !ip.IsLoopback() {
		return errors.New("settings: admin: tunnel_listen must be a loopback IP address (127.0.0.1 or [::1]) with a port")
	}
	if !validHostname(a.Hostname) {
		return errors.New("settings: admin: hostname must be a lower-case DNS name such as admin.example.com")
	}
	if a.TLSCertFile == "" || a.TLSKeyFile == "" {
		return errors.New("settings: admin: tls_cert_file and tls_key_file are required")
	}
	return nil
}

// allowedPrefixes checks the direct way: https_listen and a non-empty
// allowed_ips come together (an empty list would leave the direct way open
// to nobody, a missing one to everybody), and no entry admits every address.
func allowedPrefixes(a Admin) ([]netip.Prefix, error) {
	if a.HTTPSListen == "" {
		if len(a.AllowedIPs) != 0 {
			return nil, errors.New("settings: admin: allowed_ips is only for https_listen")
		}
		return nil, nil
	}
	if err := validateListen(a.HTTPSListen); err != nil {
		return nil, fmt.Errorf("admin: https_listen: %w", err)
	}
	if a.HTTPSListen == a.TunnelListen {
		return nil, errors.New("settings: admin: https_listen must differ from tunnel_listen")
	}
	if len(a.AllowedIPs) == 0 || len(a.AllowedIPs) > MaxAllowedIPs {
		return nil, fmt.Errorf("settings: admin: https_listen needs allowed_ips with 1-%d addresses (ADR-0026 п. 5)", MaxAllowedIPs)
	}
	prefixes := make([]netip.Prefix, 0, len(a.AllowedIPs))
	for _, entry := range a.AllowedIPs {
		prefix, err := parsePrefix(entry)
		if err != nil {
			return nil, fmt.Errorf("settings: admin: allowed_ips: %q: %w", entry, err)
		}
		prefixes = append(prefixes, prefix)
	}
	return prefixes, nil
}

// prefixList parses a short list of addresses or CIDR prefixes; an empty
// list is nil.
func prefixList(name string, entries []string) ([]netip.Prefix, error) {
	if len(entries) > MaxAllowedIPs {
		return nil, fmt.Errorf("settings: %s: at most %d addresses", name, MaxAllowedIPs)
	}
	var prefixes []netip.Prefix
	for _, entry := range entries {
		prefix, err := parsePrefix(entry)
		if err != nil {
			return nil, fmt.Errorf("settings: %s: %q: %w", name, entry, err)
		}
		prefixes = append(prefixes, prefix)
	}
	return prefixes, nil
}

// parsePrefix reads an address (a /32 or /128 prefix) or a CIDR prefix
// without host bits; an IPv4 address written as IPv6 becomes IPv4.
func parsePrefix(entry string) (netip.Prefix, error) {
	var prefix netip.Prefix
	if strings.Contains(entry, "/") {
		p, err := netip.ParsePrefix(entry)
		if err != nil {
			return netip.Prefix{}, errors.New("not an address or a CIDR prefix")
		}
		if p.Masked() != p {
			return netip.Prefix{}, errors.New("the prefix has host bits set")
		}
		prefix = p
	} else {
		ip, err := netip.ParseAddr(entry)
		if err != nil || ip.Zone() != "" {
			return netip.Prefix{}, errors.New("not an address or a CIDR prefix")
		}
		prefix = netip.PrefixFrom(ip, ip.BitLen())
	}
	if prefix.Addr().Is4In6() {
		if prefix.Bits() < 96 {
			return netip.Prefix{}, errors.New("an IPv4-mapped prefix must be /96 or longer")
		}
		prefix = netip.PrefixFrom(prefix.Addr().Unmap(), prefix.Bits()-96)
	}
	if prefix.Bits() == 0 {
		return netip.Prefix{}, errors.New("a prefix that admits every address is not a list")
	}
	return prefix, nil
}

func validHostname(name string) bool {
	if len(name) == 0 || len(name) > 253 || net.ParseIP(name) != nil {
		return false
	}
	for _, label := range strings.Split(name, ".") {
		if len(label) == 0 || len(label) > 63 || label[0] == '-' || label[len(label)-1] == '-' {
			return false
		}
		for _, r := range label {
			if (r < 'a' || r > 'z') && (r < '0' || r > '9') && r != '-' {
				return false
			}
		}
	}
	return true
}

// readRecoveryKey reads the recovery public key. The key is not a secret,
// but whoever can replace the file can raise the control epoch with a key of
// their own, so the file must not be writable by group or others.
func readRecoveryKey(path string) (ed25519.PublicKey, error) {
	if path == "" {
		return nil, errors.New("path is required")
	}
	info, err := os.Stat(path)
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() {
		return nil, errors.New("not a regular file")
	}
	if runtime.GOOS != "windows" && info.Mode().Perm()&0o022 != 0 {
		return nil, errors.New("must not be writable by group or others (chmod 644)")
	}
	if info.Size() > maxRecoveryKeyBytes {
		return nil, errors.New("file is too large for a recovery public key")
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return nil, err
	}
	return epochadvance.ParsePublicKey(string(data))
}

// maxRecoveryKeyBytes bounds the recovery public key file.
const maxRecoveryKeyBytes = 256

// readPrivate reads a one-line secret file that only its owner may read.
func readPrivate(path string) (string, error) {
	if path == "" {
		return "", errors.New("path is required")
	}
	info, err := os.Stat(path)
	if err != nil {
		return "", err
	}
	if !info.Mode().IsRegular() {
		return "", errors.New("not a regular file")
	}
	if runtime.GOOS != "windows" && info.Mode().Perm()&0o077 != 0 {
		return "", errors.New("must not be readable by group or others (chmod 600)")
	}
	data, err := os.ReadFile(path)
	if err != nil {
		return "", err
	}
	value := strings.TrimSpace(string(data))
	if value == "" || strings.ContainsAny(value, "\r\n") {
		return "", errors.New("must contain exactly one non-empty line")
	}
	return value, nil
}
