package main

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync/atomic"
	"testing"
)

const auditTestSession = "mimas_ses_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"

func TestAuditDownloadPublishesAllPagesPrivately(t *testing.T) {
	var requests atomic.Int32
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != "POST" || r.URL.Path != "/api/v1/audit/export" ||
			r.Header.Get("Authorization") != "Bearer "+auditTestSession {
			t.Error("download did not use the authenticated export endpoint")
			w.WriteHeader(400)
			return
		}
		q := r.URL.Query()
		w.Header().Set("Content-Type", "application/x-ndjson")
		w.Header().Set("X-Mimas-Audit-Through", "21")
		if requests.Add(1) == 1 {
			if q.Get("after") != "0" || q.Has("through") {
				t.Error("first page has the wrong parameters")
			}
			w.Header().Set("X-Mimas-Next-After", "13")
			fmt.Fprintln(w, "{\"id\":10}\n{\"id\":13}")
		} else {
			if q.Get("after") != "13" || q.Get("through") != "21" {
				t.Error("second page lost its cursor or ceiling")
			}
			fmt.Fprintln(w, "{\"id\":21}")
		}
	}))
	defer server.Close()

	dir := t.TempDir()
	path := filepath.Join(dir, "audit.ndjson")
	err := downloadAudit(t.Context(), server.URL, path, strings.NewReader(auditTestSession+"\n"), server.Client().Transport)
	if err != nil {
		t.Fatal(err)
	}
	output, err := os.ReadFile(path)
	if err != nil || string(output) != "{\"id\":10}\n{\"id\":13}\n{\"id\":21}\n" || requests.Load() != 2 {
		t.Fatalf("downloaded %q in %d requests: %v", output, requests.Load(), err)
	}
	info, err := os.Stat(path)
	if err != nil || (runtime.GOOS != "windows" && info.Mode().Perm() != 0600) {
		t.Fatalf("export file is not private: %v, %v", info, err)
	}
	files, err := os.ReadDir(dir)
	if err != nil || len(files) != 1 {
		t.Fatalf("working file left behind: %v, %v", files, err)
	}

	if err := downloadAudit(t.Context(), server.URL, path, strings.NewReader(auditTestSession), server.Client().Transport); err == nil {
		t.Fatal("an existing export was replaced")
	}
	after, err := os.ReadFile(path)
	if err != nil || string(after) != string(output) || requests.Load() != 2 {
		t.Fatal("the previous export changed or the command contacted the panel")
	}
}

func TestAuditDownloadKeepsAnOutputCreatedMidDownload(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "audit.ndjson")
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if err := os.WriteFile(path, []byte("first export"), 0600); err != nil {
			t.Error(err)
			w.WriteHeader(500)
			return
		}
		w.Header().Set("Content-Type", "application/x-ndjson")
		w.Header().Set("X-Mimas-Audit-Through", "0")
	}))
	defer server.Close()
	if err := downloadAudit(t.Context(), server.URL, path, strings.NewReader(auditTestSession), server.Client().Transport); err == nil {
		t.Fatal("a concurrent export was replaced")
	}
	files, err := os.ReadDir(dir)
	if err != nil || len(files) != 1 {
		t.Fatalf("temporary output left behind: %v, %v", files, err)
	}
	bytes, err := os.ReadFile(path)
	if err != nil || string(bytes) != "first export" {
		t.Fatal("the already published export was changed")
	}
}

func TestAuditDownloadLeavesNoFileAfterAnIncompleteOrInvalidPage(t *testing.T) {
	for _, test := range []struct {
		name      string
		through   string
		next      string
		body      string
		truncated bool
		media     string
	}{
		{name: "short HTTP body", through: "21", body: "{\"id\":21}\n", truncated: true},
		{name: "short NDJSON row", through: "21", body: "{\"id\":21}"},
		{name: "wrong media type", through: "21", media: "text/html", body: "<html>\n"},
		{name: "changed ceiling", through: "23", body: "{\"id\":21}\n"},
		{name: "cursor is not last id", through: "21", next: "20", body: "{\"id\":19}\n"},
		{name: "duplicates", through: "21", body: "{\"id\":16}\n{\"id\":16}\n"},
		{name: "outside ceiling", through: "21", body: "{\"id\":22}\n"},
	} {
		t.Run(test.name, func(t *testing.T) {
			server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/x-ndjson")
				if r.URL.Query().Get("after") == "0" {
					w.Header().Set("X-Mimas-Audit-Through", "21")
					w.Header().Set("X-Mimas-Next-After", "13")
					fmt.Fprintln(w, "{\"id\":13}")
					return
				}
				w.Header().Set("X-Mimas-Audit-Through", test.through)
				if test.next != "" {
					w.Header().Set("X-Mimas-Next-After", test.next)
				}
				if test.media != "" {
					w.Header().Set("Content-Type", test.media)
				}
				if test.truncated {
					w.Header().Set("Content-Length", "200")
				}
				fmt.Fprint(w, test.body)
			}))
			defer server.Close()
			dir := t.TempDir()
			path := filepath.Join(dir, "audit.ndjson")
			err := downloadAudit(t.Context(), server.URL, path, strings.NewReader(auditTestSession), server.Client().Transport)
			if err == nil || strings.Contains(err.Error(), auditTestSession) {
				t.Fatal("invalid export should fail without exposing the session")
			}
			files, err := os.ReadDir(dir)
			if err != nil || len(files) != 0 {
				t.Fatalf("invalid export left files: %v, %v", files, err)
			}
		})
	}
}

func TestAuditDownloadKeepsSessionOnTheExplicitHTTPSOrigin(t *testing.T) {
	var received atomic.Int32
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		received.Add(1)
		if r.URL.Path == "/other" {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		http.Redirect(w, r, "/other", http.StatusTemporaryRedirect)
	}))
	defer server.Close()
	plain := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		received.Add(1)
		w.WriteHeader(http.StatusBadRequest)
	}))
	defer plain.Close()
	path := filepath.Join(t.TempDir(), "audit.ndjson")
	for _, rawURL := range []string{
		plain.URL, "https://me:password@example.invalid", server.URL + "/other",
		server.URL + "?key=secret", server.URL + "#fragment",
	} {
		if err := downloadAudit(t.Context(), rawURL, path, strings.NewReader(auditTestSession), server.Client().Transport); err == nil {
			t.Fatal("invalid origin accepted")
		}
	}
	for _, token := range []string{"mimas_api_AAAAA", "short", auditTestSession + "\r-header"} {
		if err := downloadAudit(t.Context(), server.URL, path, strings.NewReader(token), server.Client().Transport); err == nil {
			t.Fatal("invalid session accepted")
		}
	}
	if err := downloadAudit(t.Context(), server.URL, path, strings.NewReader(auditTestSession), nil); err == nil {
		t.Fatal("an untrusted TLS server was accepted")
	}
	if received.Load() != 0 {
		t.Fatal("request sent for invalid input or an untrusted certificate")
	}
	if err := downloadAudit(t.Context(), server.URL, path, strings.NewReader(auditTestSession), server.Client().Transport); err == nil {
		t.Fatal("redirect accepted")
	}
	if received.Load() != 1 {
		t.Fatalf("secret was sent to a redirect target: %d requests", received.Load())
	}
}
