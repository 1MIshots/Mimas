// Command mimas-panel runs the Mimas Panel backend.
//
//	mimas-panel [serve] -config /etc/mimas/panel.json [-check-config]
//	mimas-panel migrate -config /etc/mimas/panel.json
//	mimas-panel setup-token -config /etc/mimas/panel.json -out /root/mimas-setup-token [-ttl 1h]
//	mimas-panel recovery-token -config /etc/mimas/panel.json -account <name> -out /root/mimas-recovery-token [-ttl 1h]
//	mimas-panel init-ca -config /etc/mimas/panel.json
//	mimas-panel export-audit -url https://admin.example.net [-out mimas-audit.ndjson]
//
// Migrations are an explicit operator step (ADR-0002); `serve` refuses a
// database whose schema version is not the one this binary expects.
// ADR-0025: `migrate` connects as the owner of the schema
// (migrate_database_url_file); `serve` and `setup-token` connect as the
// application role (database_url_file) and refuse to start as the owner or
// as an over-privileged role.
// `setup-token` writes a one-time token for creating the first administrator
// into a new private file; the token is never printed (ADR-0017).
// `recovery-token` does the same for recovering the access of one account
// that lost its password or TOTP (ADR-0026 п. 8): the token, spent at
// POST /api/v1/recovery, sets a new password and resets TOTP.
// `init-ca` creates the panel CA for node certificates once (ADR-0019); with
// a "control" block in the settings, `serve` also runs the node control
// endpoint (mutual TLS) on its own address.
package main

import (
	"context"
	"crypto/tls"
	"errors"
	"flag"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/accessstate"
	"github.com/1mishots/mimas/panel/internal/api"
	"github.com/1mishots/mimas/panel/internal/audit"
	"github.com/1mishots/mimas/panel/internal/auth"
	"github.com/1mishots/mimas/panel/internal/commands"
	"github.com/1mishots/mimas/panel/internal/config"
	"github.com/1mishots/mimas/panel/internal/control"
	panelcrypto "github.com/1mishots/mimas/panel/internal/crypto"
	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/httpapi"
	"github.com/1mishots/mimas/panel/internal/leases"
	"github.com/1mishots/mimas/panel/internal/nodes"
	"github.com/1mishots/mimas/panel/internal/pki"
	"github.com/1mishots/mimas/panel/internal/schema"
	"github.com/1mishots/mimas/panel/internal/server"
	"github.com/1mishots/mimas/panel/internal/usage"
)

func main() {
	if err := run(os.Args[1:]); err != nil {
		slog.Error("mimas-panel stopped", "error", err.Error())
		os.Exit(1)
	}
}

func run(args []string) error {
	command := "serve"
	if len(args) > 0 && !strings.HasPrefix(args[0], "-") {
		command, args = args[0], args[1:]
	}
	if command == "export-audit" {
		ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
		defer stop()
		return runAuditDownload(ctx, args)
	}
	flags := flag.NewFlagSet("mimas-panel "+command, flag.ContinueOnError)
	configPath := flags.String("config", "/etc/mimas/panel.json", "settings file")
	checkOnly := flags.Bool("check-config", false, "validate the settings file and exit (serve)")
	out := flags.String("out", "", "new private file (setup-token, recovery-token, init-keys or backup)")
	backupInput := flags.String("in", "", "encrypted archive (verify-backup, rehearse-backup or restore)")
	backupIdentity := flags.String("identity-file", "", "private off-panel age identity file (verify-backup, rehearse-backup or restore)")
	backupDigest := flags.String("sha256", "", "trusted external ciphertext digest (verify-backup, rehearse-backup or restore)")
	ttl := flags.Duration("ttl", time.Hour, "token lifetime, at most 24h (setup-token, recovery-token)")
	account := flags.String("account", "", "the account whose access is recovered (recovery-token)")
	purpose := flags.String("purpose", "", "DEK purpose (rotate-dek)")
	newKEK := flags.String("new-kek-file", "", "new private KEK file (rotate-kek)")
	if err := flags.Parse(args); err != nil {
		return err
	}
	if flags.NArg() != 0 {
		return fmt.Errorf("unexpected arguments: %v", flags.Args())
	}
	if command == "init-keys" {
		if *out == "" {
			return errors.New("init-keys needs -out <new private file>")
		}
		if err := panelcrypto.InitKeyFile(*out); err != nil {
			return err
		}
		fmt.Println("new KEK file created; its contents are never printed")
		return nil
	}
	if command == "verify-backup" || command == "rehearse-backup" {
		ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
		defer stop()
		return checkBackupFile(ctx, command, *backupInput, *backupIdentity, *backupDigest)
	}
	load := config.Load
	if command == "migrate" || command == "backup" || command == "restore" {
		load = config.LoadForMigrate
	}
	cfg, err := load(*configPath)
	if err != nil {
		return err
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	switch command {
	case "serve":
		// Decision В9-1-а: without the recovery key a restored panel could
		// never move its nodes to a new epoch (ADR-0024 п. 4).
		if cfg.RecoveryPublicKey == nil {
			return errors.New("settings: recovery_public_key_file is required for serve (ADR-0024; create the key with mimas-recovery keygen)")
		}
		if *checkOnly {
			fmt.Println("settings are valid")
			return nil
		}
		return serve(ctx, cfg)
	case "migrate":
		return migrate(ctx, cfg)
	case "backup":
		return createBackup(ctx, cfg, *out)
	case "restore":
		return restoreBackup(ctx, cfg, *backupInput, *backupIdentity, *backupDigest)
	case "setup-token":
		return setupToken(ctx, cfg, *out, *ttl)
	case "recovery-token":
		return recoveryToken(ctx, cfg, *account, *out, *ttl)
	case "init-ca":
		return initCA(cfg)
	case "rotate-kek", "rotate-dek":
		return rotateKeys(ctx, cfg, command, *newKEK, *purpose)
	default:
		return fmt.Errorf("unknown command %q (use serve, migrate, setup-token, recovery-token, init-ca, init-keys, rotate-kek, rotate-dek, backup, verify-backup, rehearse-backup, restore or export-audit)", command)
	}
}

func openChecked(ctx context.Context, url string) (*pgxpool.Pool, error) {
	openCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	pool, err := db.Open(openCtx, url)
	if err != nil {
		return nil, err
	}
	if err := db.RequireServerVersion(openCtx, pool); err != nil {
		pool.Close()
		return nil, err
	}
	return pool, nil
}

func migrate(ctx context.Context, cfg config.Config) error {
	pool, err := openChecked(ctx, cfg.MigrateDatabaseURL())
	if err != nil {
		return err
	}
	pool.Close()
	applied, err := schema.Migrate(ctx, cfg.MigrateDatabaseURL())
	if err != nil {
		return err
	}
	expected, err := schema.ExpectedVersion()
	if err != nil {
		return err
	}
	if len(applied) == 0 {
		fmt.Printf("schema is up to date at version %d\n", expected)
	} else {
		fmt.Printf("applied migrations %v; schema is at version %d\n", applied, expected)
	}
	return nil
}

// openCurrent opens the database as the application role, requires the
// expected schema version and refuses the owner or an over-privileged role
// (ADR-0025, В19).
func openCurrent(ctx context.Context, cfg config.Config) (*pgxpool.Pool, error) {
	pool, err := openChecked(ctx, cfg.DatabaseURL())
	if err != nil {
		return nil, err
	}
	checkCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	if err := schema.CheckVersion(checkCtx, pool); err != nil {
		pool.Close()
		return nil, err
	}
	if err := schema.CheckApplicationRole(checkCtx, pool); err != nil {
		pool.Close()
		return nil, err
	}
	if err := schema.CheckColumnClasses(checkCtx, pool); err != nil {
		pool.Close()
		return nil, err
	}
	return pool, nil
}

func openKeys(ctx context.Context, cfg config.Config, pool *pgxpool.Pool) (*panelcrypto.Ring, error) {
	key, err := panelcrypto.LoadKeyFile(cfg.KEKFile)
	if err != nil {
		return nil, err
	}
	return panelcrypto.Open(ctx, pool, key)
}

func rotateKeys(ctx context.Context, cfg config.Config, command, newFile, purpose string) error {
	pool, err := openCurrent(ctx, cfg)
	if err != nil {
		return err
	}
	defer pool.Close()
	ring, err := openKeys(ctx, cfg, pool)
	if err != nil {
		return err
	}
	if command == "rotate-kek" {
		key, err := panelcrypto.LoadKeyFile(newFile)
		if err != nil {
			return err
		}
		if err := ring.RotateKEK(ctx, key); err != nil {
			return err
		}
		fmt.Println("DEKs rewrapped; configure the new kek_file before restarting serve")
		return nil
	}
	if err := ring.RotateDEK(ctx, purpose); err != nil {
		return err
	}
	fmt.Println("new DEK version selected; serve will resume reencryption in bounded batches")
	return nil
}

// setupToken writes the token into a file that did not exist before, with
// mode 600; on any error the file is removed.
func setupToken(ctx context.Context, cfg config.Config, out string, ttl time.Duration) error {
	if out == "" {
		return errors.New("setup-token needs -out <new file>")
	}
	pool, err := openCurrent(ctx, cfg)
	if err != nil {
		return err
	}
	defer pool.Close()
	// setup-token never logs anybody in: it needs no login counter keys.
	svc, err := auth.NewService(pool, auth.Hasher{}, auth.DefaultPolicy(), nil)
	if err != nil {
		return err
	}
	if err := writeTokenFile(out, func() (string, error) { return svc.CreateSetupToken(ctx, ttl) }); err != nil {
		return err
	}
	fmt.Printf("setup token written to %s; it expires in %s and works once\n", out, ttl)
	return nil
}

// recoveryToken writes a one-time token that recovers the access of account
// (ADR-0026 п. 8) the same way: a new file, mode 600, never printed.
func recoveryToken(ctx context.Context, cfg config.Config, account, out string, ttl time.Duration) error {
	if account == "" || out == "" {
		return errors.New("recovery-token needs -account <name> and -out <new file>")
	}
	pool, err := openCurrent(ctx, cfg)
	if err != nil {
		return err
	}
	defer pool.Close()
	// recovery-token never logs anybody in: it needs no login counter keys.
	svc, err := auth.NewService(pool, auth.Hasher{}, auth.DefaultPolicy(), nil)
	if err != nil {
		return err
	}
	err = writeTokenFile(out, func() (string, error) { return svc.CreateRecoveryToken(ctx, account, ttl) })
	if errors.Is(err, auth.ErrNotFound) {
		return fmt.Errorf("no active account %q", account)
	}
	if err != nil {
		return err
	}
	fmt.Printf("recovery token for %s written to %s; it expires in %s and can be used once at POST /api/v1/recovery\n", account, out, ttl)
	return nil
}

// writeTokenFile writes the token create makes into a file that did not
// exist before, with mode 600; on any error the file is removed.
func writeTokenFile(out string, create func() (string, error)) error {
	file, err := os.OpenFile(out, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if err != nil {
		return fmt.Errorf("create the token file (it must not exist yet): %w", err)
	}
	token, err := create()
	if err == nil {
		_, err = file.WriteString(token + "\n")
	}
	if cerr := file.Close(); err == nil {
		err = cerr
	}
	if err != nil {
		_ = os.Remove(out)
		return err
	}
	return nil
}

// initCA creates the panel CA once; existing files are never overwritten.
// The fingerprint is public: a node pins it at installation.
func initCA(cfg config.Config) error {
	if cfg.Control == nil {
		return errors.New("init-ca needs a \"control\" block in the settings")
	}
	ca, err := pki.Generate(time.Now())
	if err != nil {
		return err
	}
	if err := ca.WriteFiles(cfg.Control.CAKeyFile, cfg.Control.CACertFile); err != nil {
		return err
	}
	fmt.Printf("panel CA created; fingerprint (SHA-256) %s\n", ca.Fingerprint())
	return nil
}

func serve(ctx context.Context, cfg config.Config) error {
	pool, err := openCurrent(ctx, cfg)
	if err != nil {
		return err
	}
	defer pool.Close()
	ring, err := openKeys(ctx, cfg, pool)
	if err != nil {
		return err
	}
	logger := slog.Default()
	// Checked before any listener opens (ADR-0023: admin UI origins).
	if err := api.ValidateWebOrigins(cfg.WebOrigins); err != nil {
		return fmt.Errorf("settings: web_origins: %w", err)
	}
	svc, err := auth.NewService(pool, auth.Hasher{}, auth.DefaultPolicy(), ring)
	if err != nil {
		return err
	}
	var nodeStore *nodes.Store
	var controlListener net.Listener
	var controlServer *http.Server
	if cfg.Control != nil {
		ca, err := pki.Load(cfg.Control.CAKeyFile, cfg.Control.CACertFile)
		if err != nil {
			return err
		}
		nodeStore = nodes.New(pool, ca)
		tlsConfig, err := control.TLSConfig(ca, cfg.Control.ServerNames)
		if err != nil {
			return err
		}
		plain, err := net.Listen("tcp", cfg.Control.Listen)
		if err != nil {
			return errors.New("cannot listen on the configured control address")
		}
		// ADR-0026 п. 12: a connection over the limit is closed before
		// the TLS handshake.
		limited, err := limitConnections(plain, cfg.Control.Connections(), logger, "control")
		if err != nil {
			_ = plain.Close()
			return err
		}
		controlListener = tls.NewListener(limited, tlsConfig)
		controlServer = server.New(api.AccessLog(logger, control.Handler(control.Stores{Nodes: nodeStore, Commands: commands.New(pool), Access: accessstate.New(pool),
			Usage: usage.New(pool), Leases: leases.New(pool, cfg.AuthorizationLeaseTTL), RecoveryKey: cfg.RecoveryPublicKey}, logger)))
		slog.Info("node control endpoint listening", "address", plain.Addr().String(), "ca_fingerprint", ca.Fingerprint())
	}
	// ADR-0021 (R19): old finished commands are removed in the background.
	purgeCtx, stopPurge := context.WithCancel(ctx)
	defer stopPurge()
	go purgeHistory(purgeCtx, commands.New(pool), logger)
	// ADR-0021 Н2: overdue commands are finished in the background too.
	go expireCommands(purgeCtx, commands.New(pool), logger, 30*time.Second)
	// ADR-0025: old audit records are removed by the owner's function, and
	// closed windows of failed logins under unknown names become records.
	go purgeAudit(purgeCtx, pool, cfg.AuditRetentionDays, logger, time.Hour)
	go flushLoginFailures(purgeCtx, svc, logger, time.Minute)
	go reencryptKeys(purgeCtx, ring, logger)
	// ADR-0028: only this maintenance retires an old login-throttle version.
	go retireLoginThrottle(purgeCtx, ring, logger, 10*time.Minute)
	health := httpapi.NewHealth(pool, 2*time.Second)
	mux := http.NewServeMux()
	mux.Handle("/healthz", health)
	mux.Handle("/readyz", health)
	// ADR-0026 п. 1–3: with an `admin` block the admin routes are served only
	// on the administrator's own HTTPS listener, and `listen` keeps the
	// integration routes; without it every route stays on `listen` (A1).
	listenClass, origins := api.ClassAll, cfg.WebOrigins
	if cfg.Admin != nil {
		listenClass, origins = api.ClassIntegration, nil
	} else {
		logger.Warn("no admin block in the settings: the admin API is served on listen as in A1 (ADR-0026 step 10)")
	}
	if cfg.Admin != nil && cfg.IntegrationAllowed() == nil {
		// ADR-0026 п. 6: allowed, but the owner should see it.
		logger.Warn("integration addresses are not restricted: integration.allowed_ips is empty (a token is still required)")
	}
	// ADR-0026 п. 6–7: the client address comes through trusted_proxies, and
	// the integration list is checked before any token.
	apiHandler, err := api.New(svc, pool, nodeStore, logger, api.Options{WebOrigins: origins, Class: listenClass,
		TrustedProxies: cfg.TrustedProxies(), AllowedIPs: cfg.IntegrationAllowed(),
		LoginPerMinute: cfg.LoginPerMinute, Listener: "listen",
		IntegrationTokenPerMinute: cfg.IntegrationTokenPerMinute, IntegrationAddressPerMinute: cfg.IntegrationAddressPerMinute,
		RecoveryKey: cfg.RecoveryPublicKey})
	if err != nil {
		closeAll(controlListener)
		return fmt.Errorf("settings: web_origins: %w", err)
	}
	mux.Handle("/api/", apiHandler)
	servers := []served{}
	if controlServer != nil {
		servers = append(servers, served{controlListener, controlServer})
	}
	if cfg.Admin != nil {
		admin, err := adminServers(cfg, svc, pool, nodeStore, logger)
		if err != nil {
			closeAll(controlListener)
			return err
		}
		servers = append(servers, admin...)
	}
	plain, err := net.Listen("tcp", cfg.Listen)
	if err != nil {
		closeServed(servers)
		return errors.New("cannot listen on the configured address")
	}
	listener, err := limitConnections(plain, cfg.Connections, logger, "listen")
	if err != nil {
		_ = plain.Close()
		closeServed(servers)
		return err
	}
	slog.Info("mimas-panel listening", "address", listener.Addr().String(),
		"authorization_lease_ttl", cfg.AuthorizationLeaseTTL.String())
	servers = append(servers, served{listener, server.New(api.AccessLog(logger, mux))})
	// Every server stops together: when one fails, the others are shut down too.
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	results := make(chan error, len(servers))
	for _, s := range servers {
		go func() { results <- server.Run(ctx, s.listener, s.server, cfg.ShutdownTimeout) }()
	}
	errs := []error{<-results}
	cancel()
	for range len(servers) - 1 {
		errs = append(errs, <-results)
	}
	return errors.Join(errs...)
}

// served is one listener of serve and its server.
type served struct {
	listener net.Listener
	server   *http.Server
}

func closeAll(listeners ...net.Listener) {
	for _, l := range listeners {
		if l != nil {
			_ = l.Close()
		}
	}
}

func closeServed(servers []served) {
	for _, s := range servers {
		_ = s.listener.Close()
	}
}

// adminServers opens the administrator's own listeners (ADR-0026 п. 1, 5):
// HTTPS on the loopback address of the SSH tunnel and, when configured, the
// direct way open only to admin.allowed_ips. Both use the admin hostname's
// certificate, bound connections before TLS and serve only the admin routes,
// each under its own Host and Origin; a session is valid on both.
func adminServers(cfg config.Config, svc *auth.Service, pool *pgxpool.Pool, nodeStore *nodes.Store, logger *slog.Logger) ([]served, error) {
	a := cfg.Admin
	cert, err := server.LoadCertificate(a.TLSCertFile, a.TLSKeyFile, a.Hostname, logger)
	if err != nil {
		return nil, fmt.Errorf("settings: admin: %w", err)
	}
	// Each admin listener counts its own attempts (ADR-0026 п. 13).
	handler := func(origin, listener string) (http.Handler, error) {
		h, err := api.New(svc, pool, nodeStore, logger, api.Options{WebOrigins: []string{origin}, Class: api.ClassAdmin,
			LoginPerMinute: cfg.LoginPerMinute, Listener: listener, RecoveryKey: cfg.RecoveryPublicKey})
		if err != nil {
			return nil, fmt.Errorf("settings: admin: %w", err)
		}
		return api.AccessLog(logger, h), nil
	}
	tunnelHandler, err := handler(a.Origin(), "admin")
	if err != nil {
		return nil, err
	}
	plain, err := net.Listen("tcp", a.TunnelListen)
	if err != nil {
		return nil, errors.New("cannot listen on the configured admin tunnel address")
	}
	// Every tunnel connection comes from the loopback address: no
	// per-address bound there.
	limited, err := limitConnections(plain, config.Connections{Max: a.Connections().Max}, logger, "admin")
	if err != nil {
		_ = plain.Close()
		return nil, err
	}
	slog.Info("admin listener", "address", plain.Addr().String(), "origin", a.Origin())
	servers := []served{{tls.NewListener(limited, server.AdminTLS(cert)), server.New(tunnelHandler)}}
	if a.HTTPSListen == "" {
		return servers, nil
	}
	directHandler, err := handler(a.HTTPSOrigin(), "admin_https")
	if err != nil {
		closeServed(servers)
		return nil, err
	}
	direct, err := net.Listen("tcp", a.HTTPSListen)
	if err != nil {
		closeServed(servers)
		return nil, errors.New("cannot listen on the configured admin https address")
	}
	// ADR-0026 п. 11: an address outside allowed_ips is closed before the
	// connection limit and before TLS; one drop record a minute for both.
	dropped := server.DropLog(logger, "admin_https", time.Minute)
	allowed, err := server.Allow(direct, a.AllowedPrefixes(), dropped)
	if err == nil {
		limits := a.Connections()
		allowed, err = server.Limit(allowed, server.Limits{Total: limits.Max, PerAddress: limits.MaxPerAddress}, dropped)
	}
	if err != nil {
		_ = direct.Close()
		closeServed(servers)
		return nil, err
	}
	slog.Info("admin https listener", "address", direct.Addr().String(), "origin", a.HTTPSOrigin(),
		"allowed_ips", len(a.AllowedPrefixes()))
	return append(servers, served{tls.NewListener(allowed, server.AdminTLS(cert)), server.New(directHandler)}), nil
}

// limitConnections bounds the connections one listener holds at once
// (ADR-0026 п. 12): a flood of connections must not use up the memory of
// the server. Drops are logged at most once a minute per listener.
func limitConnections(inner net.Listener, limits config.Connections, logger *slog.Logger, name string) (net.Listener, error) {
	return server.Limit(inner, server.Limits{Total: limits.Max, PerAddress: limits.MaxPerAddress},
		server.DropLog(logger, name, time.Minute))
}

func reencryptKeys(ctx context.Context, ring *panelcrypto.Ring, logger *slog.Logger) {
	ticker := time.NewTicker(time.Minute)
	defer ticker.Stop()
	for {
		moved, err := ring.Reencrypt(ctx, 100)
		if err != nil && ctx.Err() == nil {
			logger.Error("secret reencryption failed")
		}
		if err == nil && moved == 100 {
			continue
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

// retireLoginThrottle retires the previous login-throttle key version (or
// the SHA-256 version 0) once its transition window has passed (ADR-0028).
// Reencryption never does; a failure is logged and tried again later.
func retireLoginThrottle(ctx context.Context, ring *panelcrypto.Ring, logger *slog.Logger, every time.Duration) {
	ticker := time.NewTicker(every)
	defer ticker.Stop()
	for {
		if n, err := ring.RetireLoginThrottle(ctx); err != nil && ctx.Err() == nil {
			logger.Error("login counter key retirement failed")
		} else if n > 0 {
			logger.Info("old login counter key version retired", "versions", n)
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

// expireCommands finishes overdue commands every interval (ADR-0021 Н2): a
// queued one as expired, a delivered one as needs_check. Delivery does the
// same for its node first; this covers nodes that do not come back. A
// failure is logged and tried again at the next interval.
func expireCommands(ctx context.Context, cmds *commands.Store, logger *slog.Logger, every time.Duration) {
	ticker := time.NewTicker(every)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
		if err := cmds.ExpireDue(ctx); err != nil && ctx.Err() == nil {
			logger.Error("command expiry failed")
		}
	}
}

// purgeHistory removes old commands with a known outcome once an hour
// (ADR-0021, R19): a batch at a time, never holding a node row, never a
// waiting, delivered or needs_check command. A failure is logged and tried
// again an hour later.
func purgeHistory(ctx context.Context, cmds *commands.Store, logger *slog.Logger) {
	ticker := time.NewTicker(time.Hour)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
		removed, err := cmds.Purge(ctx, commands.DefaultRetention)
		if err != nil && ctx.Err() == nil {
			logger.Error("command history purge failed")
			continue
		}
		if removed > 0 {
			logger.Info("command history purged", "removed", removed)
		}
	}
}

// purgeAudit removes audit records older than the retention every interval,
// starting at once (ADR-0025): only through the owner's function, a batch at
// a time. A failure is logged and tried again at the next interval.
func purgeAudit(ctx context.Context, pool *pgxpool.Pool, retentionDays int, logger *slog.Logger, every time.Duration) {
	ticker := time.NewTicker(every)
	defer ticker.Stop()
	for {
		removed, err := audit.Purge(ctx, pool, retentionDays, 1000)
		if err != nil && ctx.Err() == nil {
			logger.Error("audit purge failed")
		} else if removed > 0 {
			logger.Info("audit records purged", "removed", removed, "retention_days", retentionDays)
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

// flushLoginFailures writes closed windows of failed logins under unknown
// names as audit records every interval (ADR-0025). A failure is logged and
// tried again at the next interval; the counters stay in the database.
func flushLoginFailures(ctx context.Context, svc *auth.Service, logger *slog.Logger, every time.Duration) {
	ticker := time.NewTicker(every)
	defer ticker.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
		if _, err := svc.FlushUnknownFailures(ctx, time.Minute); err != nil && ctx.Err() == nil {
			logger.Error("failed-login windows could not be written")
		}
	}
}
