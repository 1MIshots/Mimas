package api

import (
	"encoding/json"
	"io"
	"log/slog"
	"net/http/httptest"
	"net/netip"
	"testing"
)

// ADR-0026 п. 6–7 (A2 step 10в-2): on `listen` the client's address comes
// through trusted proxies, and integration.allowed_ips is checked before
// any token. A request that is refused never reaches routing or the token
// check (an unknown path answers 404 only when it got that far).

func addressHandler(t *testing.T, opts Options) func(peer string, forwarded ...string) (int, string) {
	t.Helper()
	h, err := newAPI(nil, nil, nil, slog.New(slog.NewTextHandler(io.Discard, nil)), opts, confirmedForTests{})
	if err != nil {
		t.Fatal(err)
	}
	return func(peer string, forwarded ...string) (int, string) {
		r := httptest.NewRequest("GET", "/api/v1/no-such-route", nil)
		r.RemoteAddr = peer
		for _, v := range forwarded {
			r.Header.Add("X-Forwarded-For", v)
		}
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		var body map[string]any
		_ = json.Unmarshal(w.Body.Bytes(), &body)
		code, _ := body["error"].(string)
		return w.Code, code
	}
}

func list(entries ...string) []netip.Prefix {
	var out []netip.Prefix
	for _, e := range entries {
		out = append(out, netip.MustParsePrefix(e))
	}
	return out
}

func TestTheIntegrationListenerChecksTheClientAddressFirst(t *testing.T) {
	call := addressHandler(t, Options{Class: ClassIntegration, TrustedProxies: list("127.0.0.1/32"),
		AllowedIPs: list("203.0.113.0/24")})
	for _, c := range []struct {
		name      string
		peer      string
		forwarded []string
		status    int
		code      string
	}{
		{"the bot through Nginx", "127.0.0.1:4000", []string{"203.0.113.5"}, 404, "not_found"},
		{"another client through Nginx", "127.0.0.1:4000", []string{"198.51.100.1"}, 403, "address_not_allowed"},
		{"a forged entry on the left", "127.0.0.1:4000", []string{"203.0.113.5, 198.51.100.1"}, 403, "address_not_allowed"},
		{"Nginx without the header", "127.0.0.1:4000", nil, 400, "forwarded_for_invalid"},
		{"the bot directly", "203.0.113.9:4000", nil, 404, "not_found"},
		{"another client directly, forging the header", "198.51.100.1:4000", []string{"203.0.113.5"}, 403, "address_not_allowed"},
	} {
		if status, code := call(c.peer, c.forwarded...); status != c.status || code != c.code {
			t.Errorf("%s: %d %s, want %d %s", c.name, status, code, c.status, c.code)
		}
	}
	// Without a list the address is not restricted, but a proxy must still
	// say who the client is.
	open := addressHandler(t, Options{Class: ClassIntegration, TrustedProxies: list("127.0.0.1/32")})
	if status, code := open("127.0.0.1:4000", "198.51.100.1"); status != 404 {
		t.Errorf("no list: %d %s", status, code)
	}
	if status, code := open("127.0.0.1:4000"); status != 400 || code != "forwarded_for_invalid" {
		t.Errorf("no list, Nginx without the header: %d %s", status, code)
	}
	// The single A1 listener takes the proxy rules too.
	single := addressHandler(t, Options{TrustedProxies: list("127.0.0.1/32")})
	if status, code := single("127.0.0.1:4000"); status != 400 || code != "forwarded_for_invalid" {
		t.Errorf("single listener, Nginx without the header: %d %s", status, code)
	}
}

func TestAddressOptionsAreChecked(t *testing.T) {
	logger := slog.New(slog.NewTextHandler(io.Discard, nil))
	for name, opts := range map[string]Options{
		// No proxy stands before an admin listener (ADR-0026 п. 1).
		"proxies before the admin listener":    {Class: ClassAdmin, WebOrigins: []string{testOrigin}, TrustedProxies: list("127.0.0.1/32")},
		"the bot's list on the admin listener": {Class: ClassAdmin, WebOrigins: []string{testOrigin}, AllowedIPs: list("203.0.113.0/24")},
		// On the single listener the bot's list would cut the administrator off.
		"the bot's list on the single listener": {AllowedIPs: list("203.0.113.0/24")},
	} {
		if _, err := newAPI(nil, nil, nil, logger, opts, confirmedForTests{}); err == nil {
			t.Errorf("%s: accepted", name)
		}
	}
}
