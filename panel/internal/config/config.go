// Package config loads the Mimas Panel settings file.
//
// The database URL contains credentials, so it is read from a separate file
// that must be private to the service user; it is never part of the settings
// JSON, an environment variable or a command-line argument (ADR-0003 rule for
// secrets) and is never printed. The AuthorizationLease TTL is a required
// parameter without a default: its value for a release is chosen only after
// the recovery measurements of ADR-0013.
package config

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"runtime"
	"strconv"
	"strings"
	"time"
)

const (
	// MinAuthorizationLeaseTTL and MaxAuthorizationLeaseTTL bound the accepted
	// value; MaxAuthorizationLeaseTTL matches the node limit (ADR-0013).
	MinAuthorizationLeaseTTL = time.Minute
	MaxAuthorizationLeaseTTL = 7 * 24 * time.Hour
	DefaultShutdownTimeout   = 10 * time.Second
	maxSettingsBytes         = 1 << 16
)

// Config is the validated panel configuration.
type Config struct {
	Listen                string
	AuthorizationLeaseTTL time.Duration
	ShutdownTimeout       time.Duration
	databaseURL           secret
}

// secret keeps a credential out of every fmt verb.
type secret string

func (secret) String() string   { return "[redacted]" }
func (secret) GoString() string { return "[redacted]" }

// DatabaseURL returns the PostgreSQL connection string.
func (c Config) DatabaseURL() string { return string(c.databaseURL) }

// fmt prints unexported fields by reflection and ignores their methods, so
// Config itself must redact (found by TestTheDatabaseURLNeverAppears...).
func (c Config) String() string {
	return fmt.Sprintf("{Listen:%s AuthorizationLeaseTTL:%s ShutdownTimeout:%s DatabaseURL:[redacted]}",
		c.Listen, c.AuthorizationLeaseTTL, c.ShutdownTimeout)
}

// GoString redacts %#v as well; it does not reuse String, so each verb is
// guarded on its own (and each guard is mutation-tested).
func (c Config) GoString() string {
	return fmt.Sprintf("config.Config{Listen:%q, AuthorizationLeaseTTL:%d, ShutdownTimeout:%d, DatabaseURL:\"[redacted]\"}",
		c.Listen, c.AuthorizationLeaseTTL, c.ShutdownTimeout)
}

type settings struct {
	Listen                string `json:"listen"`
	DatabaseURLFile       string `json:"database_url_file"`
	AuthorizationLeaseTTL string `json:"authorization_lease_ttl"`
	ShutdownTimeout       string `json:"shutdown_timeout"`
}

// Load reads and validates the settings file at path.
func Load(path string) (Config, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return Config{}, fmt.Errorf("read settings: %w", err)
	}
	if len(data) > maxSettingsBytes {
		return Config{}, errors.New("settings file is too large")
	}
	var s settings
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&s); err != nil {
		return Config{}, fmt.Errorf("settings: %w", err)
	}
	var trailing any
	if err := decoder.Decode(&trailing); err != io.EOF {
		return Config{}, errors.New("settings: trailing data after the JSON object")
	}
	cfg := Config{Listen: s.Listen, ShutdownTimeout: DefaultShutdownTimeout}
	if err := validateListen(s.Listen); err != nil {
		return Config{}, err
	}
	if s.AuthorizationLeaseTTL == "" {
		return Config{}, errors.New("settings: authorization_lease_ttl is required (no default; ADR-0013)")
	}
	ttl, err := time.ParseDuration(s.AuthorizationLeaseTTL)
	if err != nil {
		return Config{}, fmt.Errorf("settings: authorization_lease_ttl: %w", err)
	}
	if ttl < MinAuthorizationLeaseTTL || ttl > MaxAuthorizationLeaseTTL {
		return Config{}, fmt.Errorf("settings: authorization_lease_ttl must be between %v and %v",
			MinAuthorizationLeaseTTL, MaxAuthorizationLeaseTTL)
	}
	cfg.AuthorizationLeaseTTL = ttl
	if s.ShutdownTimeout != "" {
		timeout, err := time.ParseDuration(s.ShutdownTimeout)
		if err != nil || timeout <= 0 || timeout > 5*time.Minute {
			return Config{}, errors.New("settings: shutdown_timeout must be a positive duration up to 5m")
		}
		cfg.ShutdownTimeout = timeout
	}
	url, err := readPrivate(s.DatabaseURLFile)
	if err != nil {
		return Config{}, fmt.Errorf("settings: database_url_file: %w", err)
	}
	cfg.databaseURL = secret(url)
	return cfg, nil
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
	return nil
}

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
