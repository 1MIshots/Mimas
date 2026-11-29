// Command mimas-panel runs the Mimas Panel backend.
//
//	mimas-panel [serve] -config /etc/mimas/panel.json [-check-config]
//	mimas-panel migrate -config /etc/mimas/panel.json
//	mimas-panel setup-token -config /etc/mimas/panel.json -out /root/mimas-setup-token [-ttl 1h]
//
// Migrations are an explicit operator step (ADR-0002); `serve` refuses a
// database whose schema version is not the one this binary expects.
// `setup-token` writes a one-time token for creating the first administrator
// into a new private file; the token is never printed (ADR-0017).
package main

import (
	"context"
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

	"github.com/1mishots/mimas/panel/internal/api"
	"github.com/1mishots/mimas/panel/internal/auth"
	"github.com/1mishots/mimas/panel/internal/config"
	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/httpapi"
	"github.com/1mishots/mimas/panel/internal/schema"
	"github.com/1mishots/mimas/panel/internal/server"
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
	flags := flag.NewFlagSet("mimas-panel "+command, flag.ContinueOnError)
	configPath := flags.String("config", "/etc/mimas/panel.json", "settings file")
	checkOnly := flags.Bool("check-config", false, "validate the settings file and exit (serve)")
	out := flags.String("out", "", "new file for the setup token (setup-token)")
	ttl := flags.Duration("ttl", time.Hour, "setup token lifetime, at most 24h (setup-token)")
	if err := flags.Parse(args); err != nil {
		return err
	}
	if flags.NArg() != 0 {
		return fmt.Errorf("unexpected arguments: %v", flags.Args())
	}
	cfg, err := config.Load(*configPath)
	if err != nil {
		return err
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	switch command {
	case "serve":
		if *checkOnly {
			fmt.Println("settings are valid")
			return nil
		}
		return serve(ctx, cfg)
	case "migrate":
		return migrate(ctx, cfg)
	case "setup-token":
		return setupToken(ctx, cfg, *out, *ttl)
	default:
		return fmt.Errorf("unknown command %q (use serve, migrate or setup-token)", command)
	}
}

func openChecked(ctx context.Context, cfg config.Config) (*pgxpool.Pool, error) {
	openCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	pool, err := db.Open(openCtx, cfg.DatabaseURL())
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
	pool, err := openChecked(ctx, cfg)
	if err != nil {
		return err
	}
	pool.Close()
	applied, err := schema.Migrate(ctx, cfg.DatabaseURL())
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

// openCurrent opens the database and requires the expected schema version.
func openCurrent(ctx context.Context, cfg config.Config) (*pgxpool.Pool, error) {
	pool, err := openChecked(ctx, cfg)
	if err != nil {
		return nil, err
	}
	checkCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	if err := schema.CheckVersion(checkCtx, pool); err != nil {
		pool.Close()
		return nil, err
	}
	return pool, nil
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
	svc, err := auth.NewService(pool, auth.Hasher{}, auth.DefaultPolicy())
	if err != nil {
		return err
	}
	file, err := os.OpenFile(out, os.O_WRONLY|os.O_CREATE|os.O_EXCL, 0o600)
	if err != nil {
		return fmt.Errorf("create the token file (it must not exist yet): %w", err)
	}
	token, err := svc.CreateSetupToken(ctx, ttl)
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
	fmt.Printf("setup token written to %s; it expires in %s and works once\n", out, ttl)
	return nil
}

func serve(ctx context.Context, cfg config.Config) error {
	pool, err := openCurrent(ctx, cfg)
	if err != nil {
		return err
	}
	defer pool.Close()
	logger := slog.Default()
	svc, err := auth.NewService(pool, auth.Hasher{}, auth.DefaultPolicy())
	if err != nil {
		return err
	}
	health := httpapi.NewHealth(pool, 2*time.Second)
	mux := http.NewServeMux()
	mux.Handle("/healthz", health)
	mux.Handle("/readyz", health)
	mux.Handle("/api/", api.New(svc, pool, logger))
	listener, err := net.Listen("tcp", cfg.Listen)
	if err != nil {
		return errors.New("cannot listen on the configured address")
	}
	slog.Info("mimas-panel listening", "address", listener.Addr().String(),
		"authorization_lease_ttl", cfg.AuthorizationLeaseTTL.String())
	return server.Run(ctx, listener, server.New(api.AccessLog(logger, mux)), cfg.ShutdownTimeout)
}
