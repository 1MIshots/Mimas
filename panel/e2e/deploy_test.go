// Package e2e drives the real mimas-panel binary: deployment on an empty
// database, the migrate command, refusal of an unmigrated schema, and data
// persistence across a panel restart and a PostgreSQL restart.
//
// With MIMAS_TEST_RESTART_DB_CMD the test restarts the whole PostgreSQL
// server, which drops every other connection to it. Run this package alone,
// never in parallel with other database tests (CI runs it as its own step;
// a first CI run in parallel broke a schema test with SQLSTATE 57P01).
package e2e

import (
	"bytes"
	"context"
	"fmt"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"syscall"
	"testing"
	"time"

	"github.com/jackc/pgx/v5"

	"github.com/1mishots/mimas/panel/internal/dbtest"
)

func build(t *testing.T) string {
	t.Helper()
	goBin := os.Getenv("GO_BIN")
	if goBin == "" {
		goBin = "go"
	}
	out, err := exec.Command(goBin, "env", "GOMOD").Output()
	if err != nil {
		t.Fatal(err)
	}
	root := filepath.Dir(strings.TrimSpace(string(out)))
	binary := filepath.Join(t.TempDir(), "mimas-panel")
	cmd := exec.Command(goBin, "build", "-o", binary, "./panel/cmd/mimas-panel")
	cmd.Dir = root
	if output, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("build: %v\n%s", err, output)
	}
	return binary
}

func freePort(t *testing.T) string {
	t.Helper()
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer l.Close()
	return l.Addr().String()
}

func settings(t *testing.T, databaseURL, listen string) string {
	t.Helper()
	dir := t.TempDir()
	secret := filepath.Join(dir, "database-url")
	if err := os.WriteFile(secret, []byte(databaseURL+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(dir, "panel.json")
	// The TTL value is a test parameter only; the release value is chosen later (ADR-0013).
	body := fmt.Sprintf(`{"listen":%q,"database_url_file":%q,"authorization_lease_ttl":"1h","shutdown_timeout":"5s"}`, listen, secret)
	if err := os.WriteFile(path, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

type panel struct {
	cmd    *exec.Cmd
	output *bytes.Buffer
	exited chan error
}

func start(t *testing.T, binary, cfg string) *panel {
	t.Helper()
	p := &panel{cmd: exec.Command(binary, "-config", cfg), output: new(bytes.Buffer), exited: make(chan error, 1)}
	p.cmd.Stdout, p.cmd.Stderr = p.output, p.output
	if err := p.cmd.Start(); err != nil {
		t.Fatal(err)
	}
	go func() { p.exited <- p.cmd.Wait() }()
	t.Cleanup(func() {
		if p.cmd.ProcessState == nil {
			_ = p.cmd.Process.Kill()
		}
	})
	return p
}

func (p *panel) ready(t *testing.T, listen string) {
	t.Helper()
	deadline := time.Now().Add(30 * time.Second)
	for time.Now().Before(deadline) {
		select {
		case err := <-p.exited:
			t.Fatalf("panel exited early: %v\n%s", err, p.output)
		default:
		}
		resp, err := http.Get("http://" + listen + "/readyz")
		if err == nil {
			resp.Body.Close()
			if resp.StatusCode == http.StatusOK {
				return
			}
		}
		time.Sleep(100 * time.Millisecond)
	}
	t.Fatalf("panel not ready\n%s", p.output)
}

func (p *panel) stop(t *testing.T) {
	t.Helper()
	if err := p.cmd.Process.Signal(syscall.SIGTERM); err != nil {
		t.Fatal(err)
	}
	select {
	case err := <-p.exited:
		if err != nil {
			t.Fatalf("panel did not stop cleanly: %v\n%s", err, p.output)
		}
	case <-time.After(15 * time.Second):
		t.Fatalf("panel did not stop\n%s", p.output)
	}
}

func migrate(t *testing.T, binary, cfg string) string {
	t.Helper()
	out, err := exec.Command(binary, "migrate", "-config", cfg).CombinedOutput()
	if err != nil {
		t.Fatalf("migrate: %v\n%s", err, out)
	}
	return string(out)
}

func restartDatabase(t *testing.T, databaseURL string) bool {
	t.Helper()
	command := os.Getenv("MIMAS_TEST_RESTART_DB_CMD")
	if command == "" {
		if os.Getenv("MIMAS_TEST_DATABASE_REQUIRED") == "1" {
			t.Fatal("MIMAS_TEST_RESTART_DB_CMD is required in this run")
		}
		t.Log("PostgreSQL restart not configured; only the panel is restarted")
		return false
	}
	if out, err := exec.Command("sh", "-c", command).CombinedOutput(); err != nil {
		t.Fatalf("restart PostgreSQL: %v\n%s", err, out)
	}
	deadline := time.Now().Add(90 * time.Second)
	for time.Now().Before(deadline) {
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		conn, err := pgx.Connect(ctx, databaseURL)
		if err == nil {
			conn.Close(ctx)
			cancel()
			return true
		}
		cancel()
		time.Sleep(500 * time.Millisecond)
	}
	t.Fatal("PostgreSQL did not come back after restart")
	return false
}

func TestDeployOnEmptyDatabaseAndKeepDataAcrossRestarts(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("the panel runs on Linux; SIGTERM is not available on Windows")
	}
	databaseURL := dbtest.FreshDatabase(t)
	binary := build(t)
	listen := freePort(t)
	cfg := settings(t, databaseURL, listen)

	// 1. An empty database is never served: migrations are an explicit step (ADR-0002).
	unmigrated := start(t, binary, cfg)
	select {
	case err := <-unmigrated.exited:
		if err == nil || !strings.Contains(unmigrated.output.String(), "schema") {
			t.Fatalf("panel served an unmigrated database: %v\n%s", err, unmigrated.output)
		}
	case <-time.After(30 * time.Second):
		t.Fatalf("panel kept running on an unmigrated database\n%s", unmigrated.output)
	}

	// 2. Deployment: migrate, then start.
	if out := migrate(t, binary, cfg); !strings.Contains(out, "applied") {
		t.Fatalf("migrate output: %s", out)
	}
	first := start(t, binary, cfg)
	first.ready(t, listen)

	ctx, cancel := context.WithTimeout(context.Background(), time.Minute)
	defer cancel()
	conn, err := pgx.Connect(ctx, databaseURL)
	if err != nil {
		t.Fatal(err)
	}
	var userID, entitlementID, subscriptionID string
	err = conn.QueryRow(ctx, `WITH u AS (INSERT INTO mimas.users (handle) VALUES ('alice') RETURNING id),
		e AS (INSERT INTO mimas.entitlements (user_id, source, version, quota_bytes) SELECT id, 'local', 3, 1073741824 FROM u RETURNING id, user_id),
		s AS (INSERT INTO mimas.subscriptions (user_id, entitlement_id) SELECT user_id, id FROM e RETURNING id)
		SELECT (SELECT id FROM u), (SELECT id FROM e), (SELECT id FROM s)`).Scan(&userID, &entitlementID, &subscriptionID)
	conn.Close(ctx)
	if err != nil {
		t.Fatal(err)
	}

	// 3. Restart the panel and PostgreSQL; the data and schema version stay.
	first.stop(t)
	restarted := restartDatabase(t, databaseURL)
	second := start(t, binary, cfg)
	second.ready(t, listen)
	if out := migrate(t, binary, cfg); !strings.Contains(out, "up to date") {
		t.Fatalf("second migrate changed the schema: %s", out)
	}
	conn, err = pgx.Connect(ctx, databaseURL)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close(ctx)
	var handle string
	var version, quota int64
	err = conn.QueryRow(ctx, `SELECT u.handle, e.version, e.quota_bytes FROM mimas.users u
		JOIN mimas.entitlements e ON e.user_id = u.id
		JOIN mimas.subscriptions s ON s.entitlement_id = e.id
		WHERE u.id = $1 AND e.id = $2 AND s.id = $3`, userID, entitlementID, subscriptionID).Scan(&handle, &version, &quota)
	if err != nil || handle != "alice" || version != 3 || quota != 1073741824 {
		t.Fatalf("data after restart (PostgreSQL restarted: %v): %s %d %d, %v", restarted, handle, version, quota, err)
	}
	second.stop(t)
	t.Logf("deployed on an empty database; data kept across panel restart (PostgreSQL restarted: %v)", restarted)
}
