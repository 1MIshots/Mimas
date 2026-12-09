package api

import (
	"context"
	"crypto/ed25519"
	"fmt"
	"net/http"
	"net/netip"
	"net/url"
	"strings"

	"github.com/1mishots/mimas/panel/internal/auth"
	"github.com/1mishots/mimas/panel/internal/server"
)

// Options configures the API.
type Options struct {
	// WebOrigins are the exact origins of the admin UI, such as
	// https://admin.example.com:8443 (ADR-0023 п.13, 15). Empty disables
	// browser (cookie) sessions; Bearer sessions and API tokens still work.
	// The admin listener needs its origin; the integration listener has no
	// browser sessions.
	WebOrigins []string
	// Class is the routes this handler serves (ADR-0026 п. 2): ClassAll on
	// the single A1 listener, or one listener's class.
	Class Class
	// TrustedProxies name the proxies whose X-Forwarded-For gives the
	// client's address (ADR-0026 п. 7); not on an admin listener, which has
	// no proxy in front.
	TrustedProxies []netip.Prefix
	// AllowedIPs bound the client addresses of the integration listener
	// (integration.allowed_ips, ADR-0026 п. 6); nil: not restricted.
	AllowedIPs []netip.Prefix
	// LoginPerMinute bounds setup, login and the TOTP code steps for each
	// client address (ADR-0026 п. 12); 0 leaves them unlimited, which only
	// tests use: serve always passes rate_limits.login_per_minute.
	LoginPerMinute int
	// IntegrationTokenPerMinute and IntegrationAddressPerMinute bound the
	// requests to a non-admin listener for each API token and each client
	// address (ADR-0026 п. 12); 0 leaves them unlimited (tests only).
	IntegrationTokenPerMinute   int
	IntegrationAddressPerMinute int
	// Listener names this listener in the log of refused requests.
	Listener string
	// RecoveryKey checks an uploaded EpochAdvance (ADR-0024 п. 4); serve
	// always passes recovery_public_key_file. Without it the upload answers
	// recovery_key_not_configured.
	RecoveryKey ed25519.PublicKey
}

// sessionCookieName: the __Host- prefix makes the browser keep the cookie
// only from HTTPS, for this exact host, with Path=/ and no Domain.
const sessionCookieName = "__Host-mimas_session"

// csrfHeader carries the CSRF token of a cookie session: a separate random
// value given in the login reply, never the session token (ADR-0023 п.15).
const csrfHeader = "X-Mimas-CSRF"

type web struct {
	origins map[string]bool // "https://host[:port]"
	hosts   map[string]bool // the Host header of each origin
}

// ValidateWebOrigins checks the configured admin origins.
func ValidateWebOrigins(origins []string) error {
	_, err := newWeb(origins)
	return err
}

func newWeb(origins []string) (web, error) {
	w := web{origins: map[string]bool{}, hosts: map[string]bool{}}
	for _, origin := range origins {
		u, err := url.Parse(origin)
		if err != nil || u.Scheme != "https" || u.Host == "" || u.User != nil || u.Path != "" || u.RawQuery != "" || u.Fragment != "" ||
			origin != strings.ToLower(origin) || u.Port() == "443" || strings.HasSuffix(origin, "/") || u.Hostname() == "" {
			return web{}, fmt.Errorf("web origin %q must be https://host or https://host:port in lower case, without a path and without :443", origin)
		}
		w.origins[origin] = true
		w.hosts[u.Host] = true
	}
	return w, nil
}

func (w web) enabled() bool { return len(w.origins) > 0 }

func (w web) hostAllowed(r *http.Request) bool { return w.hosts[strings.ToLower(r.Host)] }

// sameOrigin: the request comes from the admin page itself. Origin must be
// exactly the origin of the address the request came to; without Origin the
// browser must say Sec-Fetch-Site: same-origin. A page of another program on
// the administrator's computer (http://localhost:3000 and so on) fails both.
func (w web) sameOrigin(r *http.Request) bool {
	if !w.hostAllowed(r) {
		return false
	}
	origin := r.Header.Values("Origin")
	switch len(origin) {
	case 1:
		return w.origins[origin[0]] && origin[0] == "https://"+strings.ToLower(r.Host)
	case 0:
		site := r.Header.Values("Sec-Fetch-Site")
		return len(site) == 1 && site[0] == "same-origin"
	}
	return false
}

// sessionCookie returns the session cookie of the request; two of them are
// ambiguous and refused.
func sessionCookie(r *http.Request) (string, bool, error) {
	var values []string
	for _, c := range r.Cookies() {
		if c.Name == sessionCookieName {
			values = append(values, c.Value)
		}
	}
	switch len(values) {
	case 0:
		return "", false, nil
	case 1:
		return values[0], true, nil
	}
	return "", true, errBothCredentials
}

func changing(r *http.Request) bool { return r.Method != http.MethodGet && r.Method != http.MethodHead }

// credentials resolves who calls. A request with the session cookie is a
// browser request: it must come to an admin address, and a changing one
// must pass both CSRF checks (Origin and the session's own CSRF token)
// whatever else it carries — an Authorization header does not exempt it
// and, next to the cookie, is refused as ambiguous (ADR-0023 V14).
func (h *handler) credentials(r *http.Request) (auth.Principal, error) {
	token, hasCookie, err := sessionCookie(r)
	if err != nil {
		return auth.Principal{}, err
	}
	if !hasCookie {
		token := bearer(r)
		if !h.accepts(token) {
			return auth.Principal{}, auth.ErrUnauthenticated
		}
		return h.svc.Authenticate(r.Context(), token)
	}
	if !h.web.enabled() {
		return auth.Principal{}, errNoWebSessions
	}
	if !h.web.hostAllowed(r) {
		return auth.Principal{}, errWrongHost
	}
	check := changing(r)
	if check && (!h.web.sameOrigin(r) || len(r.Header.Values(csrfHeader)) != 1) {
		return auth.Principal{}, auth.ErrCSRF
	}
	if len(r.Header.Values("Authorization")) != 0 {
		return auth.Principal{}, errBothCredentials
	}
	return h.svc.AuthenticateCookie(r.Context(), token, r.Header.Get(csrfHeader), check)
}

// accepts: the admin listener takes administrator sessions only, the
// integration listener API tokens only (ADR-0026 п. 3); the kind shows in
// the token itself, so the other kind is refused without the database.
func (h *handler) accepts(token string) bool {
	kind, ok := auth.TokenKind(token)
	switch h.class {
	case ClassAdmin:
		return ok && kind == auth.KindSession
	case ClassIntegration:
		return ok && kind == auth.KindAPI
	}
	return true
}

// adminHost refuses a request that does not come to the admin address before
// anything else, a login too: the password check and the lockout counter
// never see it (ADR-0026 scenario 5).
func (h *handler) adminHost(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if !h.web.hostAllowed(r) {
			h.fail(w, "host", errWrongHost)
			return
		}
		next.ServeHTTP(w, r)
	})
}

type clientAddressKey struct{}

// clientAddress finds who sends the request (through trusted proxies) and
// checks the integration list before anything else: routing, the token and
// the password never see a refused request (ADR-0026 п. 6–7). The address
// stays in the request context for the rate limits of step 10в-3.
func (h *handler) clientAddress(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		address, err := server.ClientAddress(r, h.proxies)
		if err != nil {
			h.fail(w, "address", errForwardedFor)
			return
		}
		if h.allowed != nil && !contains(h.allowed, address) {
			h.fail(w, "address", errAddressNotAllowed)
			return
		}
		// Counted before any token is looked up: a flood with made-up
		// tokens costs no database work past the limit.
		if h.addressRequests != nil {
			if wait := h.addressRequests.Take(server.AddressKey(address)); wait > 0 {
				h.refused("address")
				h.fail(w, "rate", rateLimited{wait, "requests from this address"})
				return
			}
		}
		next.ServeHTTP(w, r.WithContext(context.WithValue(r.Context(), clientAddressKey{}, address)))
	})
}

// requestAddress is the client address of r: the one clientAddress found
// behind the trusted proxies, otherwise the peer of the connection (an
// admin listener has no proxy in front).
func requestAddress(r *http.Request) netip.Addr {
	if address, ok := r.Context().Value(clientAddressKey{}).(netip.Addr); ok {
		return address
	}
	peer, _ := netip.ParseAddrPort(r.RemoteAddr)
	return peer.Addr().Unmap()
}

func contains(prefixes []netip.Prefix, ip netip.Addr) bool {
	for _, p := range prefixes {
		if p.Contains(ip) {
			return true
		}
	}
	return false
}

func setSessionCookie(w http.ResponseWriter, token string) {
	http.SetCookie(w, &http.Cookie{Name: sessionCookieName, Value: token, Path: "/", Secure: true, HttpOnly: true,
		SameSite: http.SameSiteStrictMode})
}

func clearSessionCookie(w http.ResponseWriter) {
	http.SetCookie(w, &http.Cookie{Name: sessionCookieName, Value: "", Path: "/", MaxAge: -1, Secure: true, HttpOnly: true,
		SameSite: http.SameSiteStrictMode})
}

// secure sets the headers of every API reply (ADR-0023 п.13, plan A2 step 5)
// and gives the request its correlation_id.
func (h *handler) secure(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		r, id := withCorrelation(r)
		header := w.Header()
		header.Set("X-Correlation-ID", id)
		header.Set("Cache-Control", "no-store")
		header.Set("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
		header.Set("X-Content-Type-Options", "nosniff")
		header.Set("Referrer-Policy", "no-referrer")
		header.Set("Strict-Transport-Security", "max-age=31536000")
		next.ServeHTTP(&apiWriter{ResponseWriter: w, correlation: id}, r)
	})
}
