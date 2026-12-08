// Package webui serves the administrator's web interface (ADR-0022): the
// files the web/ build produced, embedded in the binary. Without the webui
// build tag a small stub page is embedded instead, so Go builds and tests
// need no Node; a release must carry the real UI (Built).
package webui

import (
	"bytes"
	"io/fs"
	"mime"
	"net/http"
	"path"
	"strings"
	"time"
)

// CSP is the UI's own policy (ADR-0022 п. 4): scripts, styles and requests
// only from the panel itself, images also as data: URLs (the TOTP QR code),
// no inline code, no framing.
const CSP = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; " +
	"base-uri 'none'; form-action 'self'; frame-ancestors 'none'"

// immutable: a file under assets/ has a content hash in its name.
const immutable = "public, max-age=31536000, immutable"

// Handler serves the embedded UI.
func Handler() http.Handler { return newHandler(files) }

// Built tells whether the real UI is embedded (the webui build tag).
func Built() bool { return built }

type handler struct {
	files fs.FS
	index []byte
}

func newHandler(files fs.FS) http.Handler {
	index, err := fs.ReadFile(files, "index.html")
	if err != nil {
		panic("webui: the embedded files have no index.html")
	}
	return &handler{files: files, index: index}
}

// ServeHTTP answers GET and HEAD: a file under /assets/ with a long cache,
// every other path with index.html (the UI routes itself) and no cache.
func (h *handler) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	header := w.Header()
	header.Set("Content-Security-Policy", CSP)
	header.Set("X-Content-Type-Options", "nosniff")
	header.Set("Referrer-Policy", "no-referrer")
	header.Set("Cache-Control", "no-store")
	if r.Method != http.MethodGet && r.Method != http.MethodHead {
		header.Set("Allow", "GET, HEAD")
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return
	}
	if rest, ok := strings.CutPrefix(r.URL.Path, "/assets/"); ok {
		h.asset(w, r, rest)
		return
	}
	header.Set("Content-Type", "text/html; charset=utf-8")
	http.ServeContent(w, r, "index.html", time.Time{}, bytes.NewReader(h.index))
}

// asset serves one file of assets/. The embedded file system itself refuses
// a path with "..", an empty element or a directory (fs.ValidPath).
func (h *handler) asset(w http.ResponseWriter, r *http.Request, name string) {
	data, err := fs.ReadFile(h.files, "assets/"+name)
	if err != nil {
		http.NotFound(w, r)
		return
	}
	kind := mime.TypeByExtension(path.Ext(name))
	if kind == "" {
		kind = "application/octet-stream"
	}
	w.Header().Set("Content-Type", kind)
	w.Header().Set("Cache-Control", immutable)
	http.ServeContent(w, r, name, time.Time{}, bytes.NewReader(data))
}
