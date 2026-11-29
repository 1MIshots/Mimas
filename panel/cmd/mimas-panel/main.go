// Command mimas-panel runs the Mimas Panel backend (Foundation A1, step 1:
// settings, PostgreSQL readiness and a bounded HTTP server).
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"log/slog"
	"net"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/1mishots/mimas/panel/internal/config"
	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/httpapi"
	"github.com/1mishots/mimas/panel/internal/server"
)

func main() {
	if err := run(); err != nil {
		slog.Error("mimas-panel stopped", "error", err.Error())
		os.Exit(1)
	}
}

func run() error {
	configPath := flag.String("config", "/etc/mimas/panel.json", "settings file")
	checkOnly := flag.Bool("check-config", false, "validate the settings file and exit")
	flag.Parse()
	cfg, err := config.Load(*configPath)
	if err != nil {
		return err
	}
	if *checkOnly {
		fmt.Println("settings are valid")
		return nil
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	openCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	pool, err := db.Open(openCtx, cfg.DatabaseURL())
	if err != nil {
		return err
	}
	defer pool.Close()
	if err := db.RequireServerVersion(openCtx, pool); err != nil {
		return err
	}
	listener, err := net.Listen("tcp", cfg.Listen)
	if err != nil {
		return errors.New("cannot listen on the configured address")
	}
	slog.Info("mimas-panel listening", "address", listener.Addr().String(),
		"authorization_lease_ttl", cfg.AuthorizationLeaseTTL.String())
	return server.Run(ctx, listener, server.New(httpapi.NewHealth(pool, 2*time.Second)), cfg.ShutdownTimeout)
}
