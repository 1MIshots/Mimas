package main

import (
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

const (
	testToken   = "0123456789abcdef0123456789abcdef"
	testRevoked = "fedcba9876543210fedcba9876543210"
	testLinks   = "vless://00000000-0000-0000-0000-000000000000@198.51.100.1:443?type=tcp&security=reality#A\n"
)

func newTestServer(t *testing.T) (*config, string) {
	t.Helper()
	logPath := filepath.Join(t.TempDir(), "requests.jsonl")
	f, err := os.OpenFile(logPath, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { f.Close() })
	c := &config{links: []byte(testLinks), token: testToken, revoked: testRevoked, title: "Mimas A0-03",
		total: 10 << 30, expire: 1798761600, announce: "test", updateHours: 1, logFile: f,
		now: func() time.Time { return time.Date(2026, 11, 25, 12, 0, 0, 0, time.UTC) }}
	return c, logPath
}

func get(t *testing.T, c *config, path string, hdr map[string]string) *httptest.ResponseRecorder {
	t.Helper()
	r := httptest.NewRequest(http.MethodGet, path, nil)
	for k, v := range hdr {
		r.Header.Set(k, v)
	}
	w := httptest.NewRecorder()
	c.handler().ServeHTTP(w, r)
	return w
}

func TestSubscriptionBase64AndRaw(t *testing.T) {
	c, _ := newTestServer(t)
	w := get(t, c, "/sub/"+testToken, nil)
	if w.Code != 200 {
		t.Fatalf("status %d", w.Code)
	}
	got, err := base64.StdEncoding.DecodeString(w.Body.String())
	if err != nil || string(got) != testLinks {
		t.Fatalf("base64 body: %q %v", w.Body.String(), err)
	}
	if raw := get(t, c, "/sub/"+testToken+"?format=raw", nil); raw.Body.String() != testLinks {
		t.Fatalf("raw body: %q", raw.Body.String())
	}
}

func TestStatusHeaders(t *testing.T) {
	c, _ := newTestServer(t)
	h := get(t, c, "/sub/"+testToken, nil).Header()
	want := map[string]string{
		"Profile-Title":           "base64:" + base64.StdEncoding.EncodeToString([]byte("Mimas A0-03")),
		"Subscription-Userinfo":   "upload=0; download=0; total=10737418240; expire=1798761600",
		"Profile-Update-Interval": "1",
		"Announce":                "base64:" + base64.StdEncoding.EncodeToString([]byte("test")),
		"Cache-Control":           "no-store",
	}
	for k, v := range want {
		if h.Get(k) != v {
			t.Errorf("%s = %q, want %q", k, h.Get(k), v)
		}
	}
}

func TestWrongAndRevokedTokens(t *testing.T) {
	c, _ := newTestServer(t)
	for path, code := range map[string]int{
		"/sub/" + testRevoked:      http.StatusGone,
		"/sub/" + testToken[1:]:    http.StatusNotFound,
		"/sub/":                    http.StatusNotFound,
		"/":                        http.StatusNotFound,
		"/sub/" + testToken + "/x": http.StatusNotFound,
	} {
		w := get(t, c, path, nil)
		if w.Code != code {
			t.Errorf("%s: status %d, want %d", path, w.Code, code)
		}
		if strings.Contains(w.Body.String(), "vless://") || strings.Contains(w.Body.String(), base64.StdEncoding.EncodeToString([]byte(testLinks))[:10]) {
			t.Errorf("%s: links leaked", path)
		}
	}
	// an empty revoked token must never match an empty path segment
	c.revoked = ""
	if w := get(t, c, "/sub/", nil); w.Code != http.StatusNotFound {
		t.Errorf("empty revoked token matched: %d", w.Code)
	}
}

func TestOnlyGetAndHead(t *testing.T) {
	c, _ := newTestServer(t)
	r := httptest.NewRequest(http.MethodPost, "/sub/"+testToken, nil)
	w := httptest.NewRecorder()
	c.handler().ServeHTTP(w, r)
	if w.Code != http.StatusMethodNotAllowed {
		t.Fatalf("POST: %d", w.Code)
	}
}

// The request log is what A0-03 is about (which metadata the client sends),
// but it must not contain the token, secrets or raw device identifiers.
func TestRequestLogKeepsMetadataNotSecrets(t *testing.T) {
	c, logPath := newTestServer(t)
	get(t, c, "/sub/"+testToken, map[string]string{
		"User-Agent": "Happ/3.0.0", "X-Hwid": "device-123-secret", "X-Device-Os": "Android",
		"X-Ver-Os": "14", "X-Device-Model": "Pixel", "Authorization": "Bearer s3cret", "Cookie": "a=b",
	})
	get(t, c, "/sub/"+testRevoked, map[string]string{"User-Agent": "Happ/3.0.0"})
	b, _ := os.ReadFile(logPath)
	log := string(b)
	for _, leak := range []string{testToken, testRevoked, "device-123-secret", "s3cret", "a=b"} {
		if strings.Contains(log, leak) {
			t.Errorf("request log contains %q", leak)
		}
	}
	var e logEntry
	if err := json.Unmarshal([]byte(strings.SplitN(log, "\n", 2)[0]), &e); err != nil {
		t.Fatal(err)
	}
	if e.Route != "/sub/<token>" || e.Status != 200 || e.Headers["User-Agent"] != "Happ/3.0.0" || e.Headers["X-Device-Os"] != "Android" {
		t.Fatalf("log entry: %+v", e)
	}
	if !strings.HasPrefix(e.Headers["X-Hwid"], "<sha256:") || !strings.Contains(e.Headers["X-Hwid"], "len=17") {
		t.Fatalf("x-hwid not reduced to a hash: %q", e.Headers["X-Hwid"])
	}
	if !strings.Contains(log, `"route":"/sub/<revoked>"`) {
		t.Fatal("revoked request not logged by route")
	}
}

// Found with Happ 4.11.2 on Android: its User-Agent ends with a 20-digit
// identifier ("Happ/4.11.2/Android/<digits>"); the log keeps only its length.
func TestUserAgentIdentifierNotLogged(t *testing.T) {
	c, logPath := newTestServer(t)
	get(t, c, "/sub/"+testToken, map[string]string{"User-Agent": "Happ/4.11.2/Android/12345678901234567890"})
	b, _ := os.ReadFile(logPath)
	if strings.Contains(string(b), "12345678901234567890") {
		t.Fatalf("identifier from User-Agent logged:\n%s", b)
	}
	if !strings.Contains(string(b), `Happ/4.11.2/Android/<20 digits>`) {
		t.Fatalf("User-Agent shape lost:\n%s", b)
	}
}

func TestSummaryHidesAddresses(t *testing.T) {
	c, logPath := newTestServer(t)
	get(t, c, "/sub/"+testToken, map[string]string{"User-Agent": "Happ/3.0.0", "X-Forwarded-For": "203.0.113.9"})
	s, err := summarize(logPath)
	if err != nil {
		t.Fatal(err)
	}
	if strings.Contains(s, "203.0.113.9") || strings.Contains(s, "192.0.2.1") {
		t.Fatalf("summary leaks an address:\n%s", s)
	}
	for _, want := range []string{"requests: 1", "`User-Agent` | 1 | `Happ/3.0.0`", "GET /sub/<token> → 200"} {
		if !strings.Contains(s, want) {
			t.Errorf("summary lacks %q:\n%s", want, s)
		}
	}
}
