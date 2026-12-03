package backup

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"time"

	"github.com/jackc/pgx/v5"
)

const (
	rehearsalAdmin    = "mimas_drill"
	rehearsalOwner    = "mimas_owner"
	rehearsalDatabase = "mimas_rehearsal"
	rehearsalPort     = "5432"
)

type rehearsalDB struct {
	socket      string
	serviceFile string
	pgRestore   string
}

func withRehearsalDB(ctx context.Context, tempDir string, use func(rehearsalDB) error) (err error) {
	if runtime.GOOS != "linux" || os.Geteuid() == 0 {
		return errors.New("backup rehearsal needs Linux and an unprivileged user")
	}
	initdb, err := rehearsalBinary(ctx, "initdb")
	if err != nil {
		return err
	}
	postgres, err := rehearsalBinary(ctx, "postgres")
	if err != nil {
		return err
	}
	restore, err := rehearsalBinary(ctx, "pg_restore")
	if err != nil {
		return err
	}
	if tempDir == "" {
		tempDir = os.TempDir()
	}
	parent, err := filepath.Abs(tempDir)
	if err != nil {
		return errors.New("cannot resolve the rehearsal working directory")
	}
	// libpq also interprets commas in --host as a list of destinations.
	if strings.Contains(parent, ",") {
		return errors.New("temporary PostgreSQL needs a TMPDIR without commas")
	}
	root, err := os.MkdirTemp(parent, "mimas-rehearsal-*")
	if err != nil {
		return errors.New("cannot create the private rehearsal directory")
	}
	var done <-chan struct{}
	var server *exec.Cmd
	defer func() {
		if done != nil && !stopRehearsalServer(server, done) {
			err = errors.Join(err, fmt.Errorf("cannot stop temporary PostgreSQL; private working directory retained at %q", root))
			return
		}
		if removeErr := os.RemoveAll(root); removeErr != nil {
			err = errors.Join(err, fmt.Errorf("cannot remove private rehearsal directory %q", root))
		}
	}()

	db := rehearsalDB{
		socket: filepath.Join(root, "socket"), serviceFile: filepath.Join(root, "pg_service.conf"), pgRestore: restore,
	}
	if len(filepath.Join(db.socket, ".s.PGSQL."+rehearsalPort)) >= 108 {
		return errors.New("temporary PostgreSQL socket path is too long; use a shorter TMPDIR")
	}
	if err := os.Mkdir(db.socket, 0700); err != nil {
		return errors.New("cannot create the private PostgreSQL socket directory")
	}
	// Explicitly shadow an inherited PGSERVICE for pgx's config parser.
	if err := os.WriteFile(db.serviceFile, []byte("[mimas_rehearsal]\n"), 0600); err != nil {
		return errors.New("cannot create the private PostgreSQL service file")
	}
	data := filepath.Join(root, "data")
	init := rehearsalCommand(ctx, initdb, "-D", data, "-U", rehearsalAdmin, "--encoding=UTF8", "--locale=C", "--auth-local=trust", "--auth-host=reject")
	if err := init.Run(); err != nil {
		return errors.Join(errors.New("cannot initialize temporary PostgreSQL"), ctx.Err())
	}
	if err := ctx.Err(); err != nil {
		return err
	}

	// Start a directly owned child so cancellation can stop PostgreSQL before
	// deleting any of its files. The private socket is its only listener.
	// -k takes a comma-separated PostgreSQL directory list. Quote one entry.
	socketSetting := `"` + strings.ReplaceAll(db.socket, `"`, `""`) + `"`
	server = exec.Command(postgres, "-D", data, "-h", "", "-k", socketSetting, "-p", rehearsalPort)
	server.Env = []string{"LC_ALL=C"}
	if err := server.Start(); err != nil {
		return errors.New("cannot start temporary PostgreSQL")
	}
	exited := make(chan struct{})
	done = exited
	go func() {
		_ = server.Wait()
		close(exited)
	}()

	if err := db.prepare(ctx, done); err != nil {
		return err
	}
	return use(db)
}

func rehearsalCommand(ctx context.Context, path string, args ...string) *exec.Cmd {
	cmd := exec.CommandContext(ctx, path, args...)
	// Explicit environment keeps libpq service files, passwords, connection
	// options and the panel's own PG* settings out of the scratch restore.
	cmd.Env = []string{"LC_ALL=C"}
	return cmd
}

func rehearsalBinary(ctx context.Context, name string) (string, error) {
	path, err := exec.LookPath(name)
	if err != nil {
		return "", fmt.Errorf("backup rehearsal needs PostgreSQL 18 %s in PATH", name)
	}
	version, err := rehearsalCommand(ctx, path, "--version").Output()
	release, ok := strings.CutPrefix(string(version), name+" (PostgreSQL) ")
	if err != nil || !ok || !postgres18(release) {
		return "", errors.Join(fmt.Errorf("backup rehearsal needs PostgreSQL 18 %s in PATH", name), ctx.Err())
	}
	return path, nil
}

func stopRehearsalServer(server *exec.Cmd, done <-chan struct{}) bool {
	_ = server.Process.Signal(os.Interrupt)
	select {
	case <-done:
		return true
	case <-time.After(5 * time.Second):
	}
	_ = server.Process.Signal(syscall.SIGQUIT)
	select {
	case <-done:
		return true
	case <-time.After(5 * time.Second):
		return false
	}
}

func (c rehearsalDB) config(user, database string) (*pgx.ConnConfig, error) {
	opts := url.Values{
		"host": {"/tmp"}, "port": {rehearsalPort}, "user": {user},
		"sslmode": {"disable"}, "service": {"mimas_rehearsal"}, "servicefile": {c.serviceFile},
		"passfile": {"/dev/null"}, "password": {""}, "target_session_attrs": {"any"}, "connect_timeout": {"1"},
		"min_protocol_version": {"3.0"}, "max_protocol_version": {"3.0"}, "channel_binding": {"disable"},
		"require_auth": {"none"}, "sslcertmode": {"disable"},
	}
	// A libpq URI spells a space %20, including inside the service file path.
	query := strings.ReplaceAll(opts.Encode(), "+", "%20")
	cfg, err := pgx.ParseConfig("postgresql:///" + database + "?" + query)
	if err != nil {
		return nil, errors.New("cannot configure a private PostgreSQL connection")
	}
	// The parse used a single non-TLS Unix address. Replace its path without
	// interpreting the temporary path as a comma-separated list of hosts.
	cfg.Host = c.socket
	cfg.RuntimeParams = nil
	return cfg, nil
}

func (c rehearsalDB) prepare(ctx context.Context, done <-chan struct{}) error {
	startup, cancel := context.WithTimeout(ctx, 15*time.Second)
	defer cancel()
	cfg, err := c.config(rehearsalAdmin, "postgres")
	if err != nil {
		return err
	}
	retry := time.NewTicker(50 * time.Millisecond)
	defer retry.Stop()
	for {
		conn, err := pgx.ConnectConfig(startup, cfg)
		if err == nil {
			defer conn.Close(ctx)
			// The scratch owner can restore schema objects but is not a superuser.
			// The standard group is present for references in schema definitions.
			if _, err := conn.Exec(ctx, "CREATE ROLE "+rehearsalOwner+" LOGIN; CREATE ROLE mimas_app NOLOGIN"); err != nil {
				return errors.New("cannot create temporary PostgreSQL roles")
			}
			if _, err := conn.Exec(ctx, "CREATE DATABASE "+rehearsalDatabase+" OWNER "+rehearsalOwner+" TEMPLATE template0"); err != nil {
				return errors.New("cannot create the temporary rehearsal database")
			}
			return nil
		}
		select {
		case <-startup.Done():
			return errors.Join(errors.New("temporary PostgreSQL did not become ready"), ctx.Err())
		case <-done:
			return errors.New("temporary PostgreSQL exited before it became ready")
		case <-retry.C:
		}
	}
}

func (c rehearsalDB) restore(ctx context.Context, dump io.Reader) error {
	// Ownership and ACLs depend on the target installation. The drill checks
	// schema and data using its own owner, independent of production roles.
	cmd := rehearsalCommand(ctx, c.pgRestore, "--format=custom", "--exit-on-error", "--single-transaction",
		"--no-owner", "--no-acl", "--no-password", "--host", c.socket, "--port", rehearsalPort,
		"--username", rehearsalOwner, "--dbname", rehearsalDatabase)
	cmd.Stdin = dump
	if err := cmd.Run(); err != nil {
		return errors.Join(errRehearsalRestore, ctx.Err())
	}
	return nil
}
