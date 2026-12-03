package e2e

import (
	"bufio"
	"encoding/json"
	"encoding/pem"
	"net/http/httptest"
	"net/http/httputil"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"

	"github.com/jackc/pgx/v5"

	"github.com/1mishots/mimas/panel/internal/audit"
	"github.com/1mishots/mimas/panel/internal/dbtest"
)

func TestDownloadAuditExportWithTheRealBinary(t *testing.T) {
	if runtime.GOOS != "linux" {
		t.Skip("the CLI fixture uses the Linux trust store")
	}
	database := dbtest.Fresh(t)
	binary := build(t)
	listen := freePort(t)
	cfg := settings(t, database, listen)
	migrate(t, binary, cfg)

	// A full page of fixtures plus the normal login/setup records must take
	// at least two requests. No panel process is running during this seed.
	conn, err := pgx.Connect(t.Context(), database.AppURL)
	if err != nil {
		t.Fatal(err)
	}
	defer conn.Close(t.Context())
	if _, err := conn.Exec(t.Context(), `
		INSERT INTO mimas.audit_events (actor_kind, action)
		SELECT 'system', 'export.fixture' FROM generate_series(1, 500)
	`); err != nil {
		t.Fatal(err)
	}

	tokFile := filepath.Join(t.TempDir(), "setup-token")
	if out, err := exec.Command(binary, "setup-token", "-config", cfg, "-out", tokFile).CombinedOutput(); err != nil {
		t.Fatalf("setup-token: %v\n%s", err, out)
	}
	tok, err := os.ReadFile(tokFile)
	if err != nil {
		t.Fatal(err)
	}
	panel := start(t, binary, cfg)
	panel.ready(t, listen)
	c := client{t: t, base: "http://" + listen}
	const passphrase = "audit test administrator passphrase"
	c.must(201, "POST", "/api/v1/setup", "", map[string]string{
		"setup_token": strings.TrimSpace(string(tok)), "username": "admin", "password": passphrase,
	})
	device := &phone{}
	session := c.login("admin", passphrase, device)
	c.must(200, "POST", "/api/v1/sessions/current/confirmation", session, map[string]string{"code": device.code(t)})

	rows, err := conn.Query(t.Context(), "SELECT id FROM mimas.audit_events ORDER BY id")
	if err != nil {
		t.Fatal(err)
	}
	want, err := pgx.CollectRows(rows, pgx.RowTo[int64])
	if err != nil {
		t.Fatal(err)
	}

	target, err := url.Parse(c.base)
	if err != nil {
		t.Fatal(err)
	}
	gateway := httptest.NewTLSServer(httputil.NewSingleHostReverseProxy(target))
	defer gateway.Close()
	root := filepath.Join(t.TempDir(), "test-ca.pem")
	cert := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: gateway.Certificate().Raw})
	if err := os.WriteFile(root, cert, 0600); err != nil {
		t.Fatal(err)
	}
	dir := t.TempDir()
	file := filepath.Join(dir, "mimas-audit.ndjson")
	cmd := exec.CommandContext(t.Context(), binary, "export-audit", "-url", gateway.URL, "-out", file)
	cmd.Dir = dir
	cmd.Env = append(os.Environ(), "SSL_CERT_FILE="+root)
	cmd.Stdin = strings.NewReader(session + "\n")
	if out, err := cmd.CombinedOutput(); err != nil || strings.Contains(string(out), session) {
		t.Fatalf("export-audit failed or exposed the session, exit error %v", err)
	}

	info, err := os.Stat(file)
	if err != nil || info.Mode().Perm() != 0600 {
		t.Fatalf("audit file is not private: %v, %v", info, err)
	}
	download, err := os.Open(file)
	if err != nil {
		t.Fatal(err)
	}
	defer download.Close()
	scanner := bufio.NewScanner(download)
	var received []int64
	for scanner.Scan() {
		var event audit.Entry
		if err := json.Unmarshal(scanner.Bytes(), &event); err != nil {
			t.Fatalf("download is not NDJSON: %v", err)
		}
		received = append(received, event.ID)
	}
	if err := scanner.Err(); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(received, want) {
		t.Fatalf("downloaded %d ordered ids, want %d exact ids", len(received), len(want))
	}
	pages := (len(want) + 499) / 500
	audited := c.must(200, "GET", "/api/v1/audit?action=audit.export", session, nil)["events"].([]any)
	if pages < 2 || len(audited) != pages {
		t.Fatalf("expected %d pages, audited %d", pages, len(audited))
	}
	panel.stop(t)
	t.Logf("downloaded %d NDJSON records in %d pages; one audit event per page", len(received), pages)
}
