//go:build webui

package webui

import (
	"io/fs"
	"net/http"
	"regexp"
	"strings"
	"testing"
)

var (
	scriptTag = regexp.MustCompile(`(?is)<script\b([^>]*)>(.*?)</script>`)
	assetRef  = regexp.MustCompile(`(?:src|href)="(/assets/[^"]+)"`)
)

// The release build carries the real UI (ADR-0022 п. 6): built with the
// webui tag, an index that loads only its own hashed files, all present,
// and nothing inline that the policy would block.
func TestTheReleaseBuildEmbedsTheRealUI(t *testing.T) {
	if !Built() {
		t.Fatal("built with the webui tag but Built() is false")
	}
	index, err := fs.ReadFile(files, "index.html")
	if err != nil {
		t.Fatal(err)
	}
	page := string(index)
	if strings.Contains(page, "не собран") {
		t.Fatal("the stub is embedded instead of the UI")
	}
	for _, m := range scriptTag.FindAllStringSubmatch(page, -1) {
		if !strings.Contains(m[1], `src="/assets/`) || strings.TrimSpace(m[2]) != "" {
			t.Fatalf("an inline or foreign script: %s", m[0])
		}
	}
	if strings.Contains(page, "<style") || strings.Contains(page, "style=") {
		t.Fatal("inline styles in the index")
	}
	refs := assetRef.FindAllStringSubmatch(page, -1)
	if len(refs) < 2 {
		t.Fatalf("the index loads %d assets, want the script and the styles", len(refs))
	}
	h := Handler()
	for _, ref := range refs {
		w := get(t, h, http.MethodGet, ref[1])
		if w.Code != http.StatusOK || w.Header().Get("Cache-Control") != immutable {
			t.Fatalf("%s: %d %q", ref[1], w.Code, w.Header().Get("Cache-Control"))
		}
	}
}
