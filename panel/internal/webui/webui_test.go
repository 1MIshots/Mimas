package webui

import (
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"testing/fstest"
)

// The UI's own policy (ADR-0022 п. 4): only its own files, no inline code.
const wantCSP = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; " +
	"base-uri 'none'; form-action 'self'; frame-ancestors 'none'"

func get(t *testing.T, h http.Handler, method, path string) *httptest.ResponseRecorder {
	t.Helper()
	w := httptest.NewRecorder()
	h.ServeHTTP(w, httptest.NewRequest(method, path, nil))
	return w
}

func testFiles() fstest.MapFS {
	return fstest.MapFS{
		"index.html":              {Data: []byte(`<!doctype html><script type="module" src="/assets/index-abc123.js"></script>`)},
		"assets/index-abc123.js":  {Data: []byte(`console.log(1)`)},
		"assets/index-abc123.css": {Data: []byte(`body{}`)},
	}
}

func TestIndexIsNeverCachedAndCarriesThePolicy(t *testing.T) {
	h := newHandler(testFiles())
	for _, path := range []string{"/", "/nodes", "/settings/accounts"} {
		w := get(t, h, http.MethodGet, path)
		if w.Code != http.StatusOK {
			t.Fatalf("%s: status %d", path, w.Code)
		}
		if !strings.Contains(w.Body.String(), "/assets/index-abc123.js") {
			t.Fatalf("%s: not the index: %q", path, w.Body.String())
		}
		hd := w.Header()
		checks := map[string]string{
			"Content-Security-Policy": wantCSP,
			"Cache-Control":           "no-store",
			"X-Content-Type-Options":  "nosniff",
			"Referrer-Policy":         "no-referrer",
			"Content-Type":            "text/html; charset=utf-8",
		}
		for k, v := range checks {
			if got := hd.Get(k); got != v {
				t.Errorf("%s: %s = %q, want %q", path, k, got, v)
			}
		}
	}
}

func TestHashedAssetsAreCachedForLong(t *testing.T) {
	h := newHandler(testFiles())
	w := get(t, h, http.MethodGet, "/assets/index-abc123.js")
	if w.Code != http.StatusOK || w.Body.String() != "console.log(1)" {
		t.Fatalf("asset: %d %q", w.Code, w.Body.String())
	}
	if got := w.Header().Get("Cache-Control"); got != "public, max-age=31536000, immutable" {
		t.Fatalf("asset cache: %q", got)
	}
	if got := w.Header().Get("Content-Type"); !strings.HasPrefix(got, "text/javascript") {
		t.Fatalf("asset type: %q", got)
	}
	if got := w.Header().Get("Content-Security-Policy"); got != wantCSP {
		t.Fatalf("asset policy: %q", got)
	}
	css := get(t, h, http.MethodGet, "/assets/index-abc123.css")
	if got := css.Header().Get("Content-Type"); !strings.HasPrefix(got, "text/css") {
		t.Fatalf("css type: %q", got)
	}
}

// A missing file under /assets/ is a missing file, not the index: a stale
// page asking for an old bundle must not get HTML as JavaScript.
func TestAMissingAssetIsNotFound(t *testing.T) {
	h := newHandler(testFiles())
	for _, path := range []string{"/assets/old-999.js", "/assets/", "/assets/../index.html"} {
		w := get(t, h, http.MethodGet, path)
		if w.Code != http.StatusNotFound {
			t.Fatalf("%s: status %d", path, w.Code)
		}
		if strings.Contains(w.Body.String(), "<script") {
			t.Fatalf("%s: served the index", path)
		}
		if got := w.Header().Get("Cache-Control"); got != "no-store" {
			t.Fatalf("%s: cache %q", path, got)
		}
	}
}

func TestHeadHasNoBodyAndOtherMethodsAreRefused(t *testing.T) {
	h := newHandler(testFiles())
	w := get(t, h, http.MethodHead, "/")
	if w.Code != http.StatusOK || w.Body.Len() != 0 {
		t.Fatalf("head: %d %d", w.Code, w.Body.Len())
	}
	for _, m := range []string{http.MethodPost, http.MethodPut, http.MethodDelete} {
		w := get(t, h, m, "/")
		if w.Code != http.StatusMethodNotAllowed || w.Header().Get("Allow") != "GET, HEAD" {
			t.Fatalf("%s: %d allow=%q", m, w.Code, w.Header().Get("Allow"))
		}
	}
}

// Without the webui build tag the stub is embedded: Go builds and tests
// need no Node (ADR-0022 п. 6), and the page says the UI is not built.
func TestTheDefaultBuildEmbedsTheStub(t *testing.T) {
	if Built() {
		t.Skip("built with the webui tag")
	}
	w := get(t, Handler(), http.MethodGet, "/")
	if w.Code != http.StatusOK {
		t.Fatalf("status %d", w.Code)
	}
	body, _ := io.ReadAll(w.Body)
	for _, want := range []string{"Веб-интерфейс не собран", "The web interface is not built"} {
		if !strings.Contains(string(body), want) {
			t.Fatalf("stub misses %q: %s", want, body)
		}
	}
	if strings.Contains(string(body), "<script") || strings.Contains(string(body), "style=") {
		t.Fatalf("the stub must work under the policy: %s", body)
	}
	if got := w.Header().Get("Content-Security-Policy"); got != wantCSP {
		t.Fatalf("stub policy: %q", got)
	}
}
