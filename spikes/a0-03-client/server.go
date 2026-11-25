// Command mimas-sub is the A0-03 spike's minimal subscription server: it
// serves one subscription so that a real Happ installation can import it,
// and records which request headers (metadata) the client actually sends.
// Not production code: no database, one token, plain HTTP on a test VPS.
//
//	mimas-sub -listen :8080 -links links.txt -token-file token -log requests.jsonl \
//	  [-title "Mimas A0-03"] [-total BYTES] [-expire UNIX] [-revoked-token-file FILE]
//
// GET /sub/<token>            base64 of the links file (one share link per line)
// GET /sub/<token>?format=raw the links as plain text
// GET /sub/<revoked token>    410 Gone (to see how the client shows a revoked link)
// anything else               404
//
// Status headers (§7, compatibility checked in A0-03): profile-title,
// subscription-userinfo, profile-update-interval, support-url,
// profile-web-page-url, announce.
package main

import (
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"flag"
	"fmt"
	"log"
	"net/http"
	"os"
	"regexp"
	"sort"
	"strings"
	"sync"
	"time"
)

type config struct {
	links        []byte // share links, one per line
	token        string
	revoked      string // optional second token answered with 410
	title        string
	total        int64 // bytes, 0 = unlimited
	expire       int64 // unix seconds, 0 = none
	announce     string
	supportURL   string
	webPageURL   string
	updateHours  int
	logPath      string
	now          func() time.Time
	mu           sync.Mutex // guards the log file
	logFile      *os.File
	redactHeader map[string]bool
}

// headers never written to the log
var secretHeaders = map[string]bool{"Authorization": true, "Cookie": true, "Proxy-Authorization": true}

// identifying headers: the log keeps only a short hash, the report only
// presence and shape
var identifyingHeaders = map[string]bool{"X-Hwid": true, "X-Device-Id": true}

// long digit runs in other headers (Happ 4.11.2 puts a 20-digit identifier at
// the end of its User-Agent) are logged only by length
var longDigits = regexp.MustCompile(`[0-9]{10,}`)

func (c *config) handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("/sub/", c.serveSub)
	mux.HandleFunc("/", func(w http.ResponseWriter, r *http.Request) {
		c.record(r, http.StatusNotFound)
		http.NotFound(w, r)
	})
	return mux
}

func equal(a, b string) bool {
	return b != "" && subtle.ConstantTimeCompare([]byte(a), []byte(b)) == 1
}

func (c *config) serveSub(w http.ResponseWriter, r *http.Request) {
	tok := strings.TrimPrefix(r.URL.Path, "/sub/")
	switch {
	case r.Method != http.MethodGet && r.Method != http.MethodHead:
		c.record(r, http.StatusMethodNotAllowed)
		w.Header().Set("Allow", "GET, HEAD")
		http.Error(w, "method not allowed", http.StatusMethodNotAllowed)
		return
	case equal(tok, c.revoked):
		c.record(r, http.StatusGone)
		http.Error(w, "subscription revoked", http.StatusGone)
		return
	case !equal(tok, c.token):
		c.record(r, http.StatusNotFound)
		http.NotFound(w, r)
		return
	}
	h := w.Header()
	h.Set("Content-Type", "text/plain; charset=utf-8")
	h.Set("Cache-Control", "no-store")
	h.Set("Profile-Title", "base64:"+base64.StdEncoding.EncodeToString([]byte(c.title)))
	h.Set("Subscription-Userinfo", fmt.Sprintf("upload=0; download=0; total=%d; expire=%d", c.total, c.expire))
	h.Set("Profile-Update-Interval", fmt.Sprint(c.updateHours))
	if c.supportURL != "" {
		h.Set("Support-Url", c.supportURL)
	}
	if c.webPageURL != "" {
		h.Set("Profile-Web-Page-Url", c.webPageURL)
	}
	if c.announce != "" {
		h.Set("Announce", "base64:"+base64.StdEncoding.EncodeToString([]byte(c.announce)))
	}
	body := []byte(base64.StdEncoding.EncodeToString(c.links))
	if r.URL.Query().Get("format") == "raw" {
		body = c.links
	}
	c.record(r, http.StatusOK)
	w.Write(body)
}

// logEntry is one request as seen by the server. The token never appears:
// the path is reduced to its route.
type logEntry struct {
	Time    string            `json:"time"`
	Method  string            `json:"method"`
	Route   string            `json:"route"`
	Query   string            `json:"query,omitempty"`
	Status  int               `json:"status"`
	Remote  string            `json:"remote"`
	Headers map[string]string `json:"headers"`
}

func (c *config) route(r *http.Request) string {
	tok, isSub := strings.CutPrefix(r.URL.Path, "/sub/")
	switch {
	case !isSub:
		return "other"
	case equal(tok, c.token):
		return "/sub/<token>"
	case equal(tok, c.revoked):
		return "/sub/<revoked>"
	default:
		return "/sub/<unknown>"
	}
}

func (c *config) record(r *http.Request, status int) {
	e := logEntry{
		Time: c.now().UTC().Format(time.RFC3339), Method: r.Method, Route: c.route(r),
		Status: status, Remote: r.RemoteAddr, Headers: map[string]string{},
	}
	if f := r.URL.Query().Get("format"); f != "" {
		e.Query = "format=" + f
	}
	for k, v := range r.Header {
		k = http.CanonicalHeaderKey(k)
		val := strings.Join(v, ", ")
		switch {
		case secretHeaders[k]:
			continue
		case identifyingHeaders[k]:
			sum := sha256.Sum256([]byte(val))
			val = fmt.Sprintf("<sha256:%s… len=%d>", hex.EncodeToString(sum[:])[:12], len(val))
		default:
			val = longDigits.ReplaceAllStringFunc(val, func(d string) string { return fmt.Sprintf("<%d digits>", len(d)) })
		}
		e.Headers[k] = val
	}
	if c.logFile == nil {
		return
	}
	var b strings.Builder
	enc := json.NewEncoder(&b)
	enc.SetEscapeHTML(false) // keep "<token>" readable in the log
	enc.Encode(e)
	c.mu.Lock()
	defer c.mu.Unlock()
	c.logFile.WriteString(b.String())
}

// summarize prints, for the report, which headers clients sent — names,
// how often and an example value, without addresses or identifiers.
func summarize(logPath string) (string, error) {
	b, err := os.ReadFile(logPath)
	if err != nil {
		return "", err
	}
	type stat struct {
		count   int
		example string
	}
	headers := map[string]*stat{}
	routes := map[string]int{}
	n := 0
	for _, line := range strings.Split(strings.TrimSpace(string(b)), "\n") {
		if line == "" {
			continue
		}
		var e logEntry
		if json.Unmarshal([]byte(line), &e) != nil {
			continue
		}
		n++
		routes[fmt.Sprintf("%s %s%s → %d", e.Method, e.Route, map[bool]string{true: "?" + e.Query}[e.Query != ""], e.Status)]++
		for k, v := range e.Headers {
			s := headers[k]
			if s == nil {
				s = &stat{example: v}
				headers[k] = s
			}
			s.count++
		}
	}
	var out strings.Builder
	fmt.Fprintf(&out, "requests: %d\n\n| Route | Count |\n|---|---|\n", n)
	for _, k := range sortedKeys(routes) {
		fmt.Fprintf(&out, "| `%s` | %d |\n", k, routes[k])
	}
	fmt.Fprintf(&out, "\n| Header | Requests | Example |\n|---|---|---|\n")
	for _, k := range sortedKeys(headers) {
		ex := headers[k].example
		if k == "X-Forwarded-For" || k == "X-Real-Ip" {
			ex = "<address hidden>"
		}
		fmt.Fprintf(&out, "| `%s` | %d | `%s` |\n", k, headers[k].count, strings.ReplaceAll(ex, "|", "\\|"))
	}
	return out.String(), nil
}

func sortedKeys[V any](m map[string]V) []string {
	k := make([]string, 0, len(m))
	for s := range m {
		k = append(k, s)
	}
	sort.Strings(k)
	return k
}

func readTrimmed(path string) (string, error) {
	if path == "" {
		return "", nil
	}
	b, err := os.ReadFile(path)
	return strings.TrimSpace(string(b)), err
}

func main() {
	listen := flag.String("listen", ":8080", "address to listen on")
	linksPath := flag.String("links", "", "file with share links, one per line")
	tokenPath := flag.String("token-file", "", "file with the subscription token")
	revokedPath := flag.String("revoked-token-file", "", "optional file with a revoked token (answered 410)")
	logPath := flag.String("log", "", "JSON-lines request log")
	title := flag.String("title", "Mimas A0-03", "profile title")
	total := flag.Int64("total", 0, "traffic limit in bytes for subscription-userinfo (0 = unlimited)")
	expire := flag.Int64("expire", 0, "expiry as unix time for subscription-userinfo (0 = none)")
	announce := flag.String("announce", "", "announce text")
	support := flag.String("support-url", "", "support URL")
	web := flag.String("web-page-url", "", "profile web page URL")
	sum := flag.String("summarize", "", "print a header summary of this request log and exit")
	flag.Parse()

	if *sum != "" {
		s, err := summarize(*sum)
		if err != nil {
			log.Fatal(err)
		}
		fmt.Print(s)
		return
	}
	links, err := os.ReadFile(*linksPath)
	if err != nil {
		log.Fatalf("links: %v", err)
	}
	tok, err := readTrimmed(*tokenPath)
	if err != nil || len(tok) < 16 {
		log.Fatalf("token file: need at least 16 characters (%v)", err)
	}
	rev, err := readTrimmed(*revokedPath)
	if err != nil {
		log.Fatalf("revoked token file: %v", err)
	}
	c := &config{links: links, token: tok, revoked: rev, title: *title, total: *total, expire: *expire,
		announce: *announce, supportURL: *support, webPageURL: *web, updateHours: 1, now: time.Now}
	if *logPath != "" {
		if c.logFile, err = os.OpenFile(*logPath, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600); err != nil {
			log.Fatal(err)
		}
	}
	srv := &http.Server{Addr: *listen, Handler: c.handler(), ReadHeaderTimeout: 10 * time.Second,
		ReadTimeout: 30 * time.Second, WriteTimeout: 30 * time.Second, MaxHeaderBytes: 16 << 10}
	log.Printf("mimas-sub listening on %s", *listen)
	log.Fatal(srv.ListenAndServe())
}
