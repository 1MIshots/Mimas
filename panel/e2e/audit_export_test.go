package e2e

import (
	"bufio"
	"encoding/json"
	"io"
	"net/http"
	"net/url"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"slices"
	"strings"
	"testing"

	"github.com/1mishots/mimas/panel/internal/audit"
	"github.com/1mishots/mimas/panel/internal/dbtest"
)

func TestDownloadAuditExportWithTheRealBinary(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("the panel runs on Linux; SIGTERM is not available on Windows")
	}
	database := dbtest.Fresh(t)
	binary := build(t)
	listen := freePort(t)
	cfg := settings(t, database, listen)
	migrate(t, binary, cfg)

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

	original := c.must(200, "GET", "/api/v1/audit?limit=500", session, nil)["events"].([]any)
	want := make([]int64, 0, len(original))
	for _, row := range original {
		want = append(want, int64(row.(map[string]any)["id"].(float64)))
	}

	file := filepath.Join(t.TempDir(), "mimas-audit.ndjson")
	f, err := os.OpenFile(file, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0600)
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	params := url.Values{"limit": {"2"}}
	pages := 0
	for {
		pages++
		if pages > len(want)+1 {
			t.Fatal("export did not terminate")
		}
		req, err := http.NewRequest(http.MethodPost, c.base+"/api/v1/audit/export?"+params.Encode(), nil)
		if err != nil {
			t.Fatal(err)
		}
		req.Header.Set("Authorization", "Bearer "+session)
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		if resp.StatusCode != 200 || resp.Header.Get("Content-Type") != "application/x-ndjson" {
			resp.Body.Close()
			t.Fatalf("export HTTP %d (%s)", resp.StatusCode, resp.Header.Get("Content-Type"))
		}
		_, err = io.Copy(f, resp.Body)
		resp.Body.Close()
		if err != nil {
			t.Fatal(err)
		}
		through := resp.Header.Get("X-Mimas-Audit-Through")
		if through == "" || (pages > 1 && through != params.Get("through")) {
			t.Fatal("unstable export ceiling")
		}
		next := resp.Header.Get("X-Mimas-Next-After")
		if next == "" {
			break
		}
		params.Set("after", next)
		params.Set("through", through)
	}
	if err := f.Close(); err != nil {
		t.Fatal(err)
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
	if pages < 2 || !slices.Equal(received, want) {
		t.Fatalf("exported ids %v, want %v (%d pages)", received, want, pages)
	}
	audited := c.must(200, "GET", "/api/v1/audit?action=audit.export", session, nil)["events"].([]any)
	if len(audited) != pages {
		t.Fatalf("downloaded %d pages, audited %d", pages, len(audited))
	}
	panel.stop(t)
	t.Logf("downloaded %d NDJSON records in %d pages; one audit event per page", len(received), pages)
}
