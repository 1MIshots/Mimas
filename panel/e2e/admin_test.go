package e2e

import (
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/json"
	"encoding/pem"
	"fmt"
	"io"
	"math/big"
	"net"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/dbtest"
)

// The test admin hostname: a name under .localhost needs no DNS and no
// public certificate (ADR-0026, test stand В23-б).
const adminHostname = "mimas-admin.localhost"

const adminPassword = "an administrator passphrase for the tunnel"

// adminCertificate writes a self-signed certificate for the admin hostname
// and its key (mode keyMode) and returns the certificate for the client's
// trust.
func adminCertificate(t *testing.T, certFile, keyFile string, serial int64, keyMode os.FileMode) *x509.Certificate {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	template := &x509.Certificate{SerialNumber: big.NewInt(serial), Subject: pkix.Name{CommonName: adminHostname},
		NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().Add(24 * time.Hour), DNSNames: []string{adminHostname},
		KeyUsage: x509.KeyUsageDigitalSignature, ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth}}
	der, err := x509.CreateCertificate(rand.Reader, template, template, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	keyDER, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		t.Fatal(err)
	}
	// The key first: the panel takes a pair only when both match.
	for _, f := range []struct {
		path string
		data []byte
		mode os.FileMode
	}{
		{keyFile, pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: keyDER}), keyMode},
		{certFile, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der}), 0o644},
	} {
		if err := os.WriteFile(f.path+".new", f.data, f.mode); err != nil {
			t.Fatal(err)
		}
		if err := os.Chmod(f.path+".new", f.mode); err != nil {
			t.Fatal(err)
		}
		if err := os.Rename(f.path+".new", f.path); err != nil {
			t.Fatal(err)
		}
	}
	cert, err := x509.ParseCertificate(der)
	if err != nil {
		t.Fatal(err)
	}
	return cert
}

// browserClient reaches the admin listener as a browser does through the
// SSH tunnel: https://<admin hostname>:<port>, the name resolving to the
// loopback address, the certificate checked against trusted.
func browserClient(address string, trusted ...*x509.Certificate) *http.Client {
	roots := x509.NewCertPool()
	for _, c := range trusted {
		roots.AddCert(c)
	}
	transport := &http.Transport{
		TLSClientConfig: &tls.Config{RootCAs: roots},
		DialContext: func(ctx context.Context, network, _ string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, network, address)
		},
		ForceAttemptHTTP2: true,
	}
	return &http.Client{Transport: transport, Timeout: 30 * time.Second}
}

type adminReply struct {
	status int
	header http.Header
	body   map[string]any
	tls    *tls.ConnectionState
}

func adminCall(t *testing.T, hc *http.Client, method, url string, headers map[string]string, body any) adminReply {
	t.Helper()
	var reader io.Reader
	if body != nil {
		data, _ := json.Marshal(body)
		reader = bytes.NewReader(data)
	}
	req, err := http.NewRequest(method, url, reader)
	if err != nil {
		t.Fatal(err)
	}
	for name, value := range headers {
		if name == "Host" {
			req.Host = value
			continue
		}
		req.Header.Set(name, value)
	}
	resp, err := hc.Do(req)
	if err != nil {
		t.Fatalf("%s %s: %v", method, url, err)
	}
	defer resp.Body.Close()
	r := adminReply{status: resp.StatusCode, header: resp.Header, tls: resp.TLS}
	_ = json.NewDecoder(resp.Body).Decode(&r.body)
	return r
}

// ADR-0026 п. 1–3 with the real binary (A2 step 10б): with an `admin` block
// the administrator works only through the HTTPS listener on loopback under
// the admin hostname; `listen` keeps the integration routes for API tokens.
func TestServeSplitsTheAdminAndIntegrationListeners(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("the panel runs on Linux")
	}
	database := dbtest.Fresh(t)
	binary := build(t)
	listen, adminAddress := freePort(t), freePort(t)
	_, port, _ := net.SplitHostPort(adminAddress)
	origin := "https://" + adminHostname + ":" + port
	dir := t.TempDir()
	secret, migrateSecret := databaseFiles(t, dir, database)
	certFile, keyFile := filepath.Join(dir, "admin.crt"), filepath.Join(dir, "admin.key")
	cfg := filepath.Join(dir, "panel.json")
	body := fmt.Sprintf(`{"listen":%q,"database_url_file":%q,"migrate_database_url_file":%q,"kek_file":%q,"recovery_public_key_file":%q,"authorization_lease_ttl":"1h","shutdown_timeout":"5s",
		"admin":{"hostname":%q,"tunnel_listen":%q,"tls_cert_file":%q,"tls_key_file":%q,"max_connections":16}}`,
		listen, secret, migrateSecret, filepath.Join(dir, "kek"), recoveryKeyFile(t, dir), adminHostname, adminAddress, certFile, keyFile)
	if err := os.WriteFile(cfg, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	migrate(t, binary, cfg)

	// A key others can read: serve refuses to start.
	adminCertificate(t, certFile, keyFile, 1, 0o644)
	ctx, cancel := context.WithTimeout(context.Background(), time.Minute) // a panel that starts anyway is killed
	defer cancel()
	out, err := exec.CommandContext(ctx, binary, "-config", cfg).CombinedOutput()
	if err == nil || !strings.Contains(string(out), "chmod 600") {
		t.Fatalf("serve with a readable admin key: %v\n%s", err, out)
	}
	first := adminCertificate(t, certFile, keyFile, 1, 0o600)

	tokenFile := filepath.Join(dir, "setup-token")
	if out, err := exec.Command(binary, "setup-token", "-config", cfg, "-out", tokenFile).CombinedOutput(); err != nil {
		t.Fatalf("setup-token: %v\n%s", err, out)
	}
	setupToken, err := os.ReadFile(tokenFile)
	if err != nil {
		t.Fatal(err)
	}
	p := start(t, binary, cfg)
	p.ready(t, listen)
	integration := client{t: t, base: "http://" + listen}
	setup := map[string]string{"setup_token": strings.TrimSpace(string(setupToken)), "username": "admin", "password": adminPassword}

	// Setup and login are not on `listen`.
	integration.must(404, "POST", "/api/v1/setup", "", setup)
	integration.must(404, "POST", "/api/v1/sessions", "", map[string]string{"username": "admin", "password": adminPassword})

	browser := browserClient(adminAddress, first)
	r := adminCall(t, browser, "POST", origin+"/api/v1/setup", nil, setup)
	if r.status != 201 {
		t.Fatalf("setup on the admin listener: %d %v", r.status, r.body)
	}
	if r.tls == nil || r.tls.NegotiatedProtocol != "h2" || r.header.Get("Strict-Transport-Security") == "" {
		t.Fatalf("admin reply: TLS %v, headers %v", r.tls, r.header)
	}

	// The browser login: the cookie is __Host- prefixed, Secure, HttpOnly,
	// SameSite=Strict, Path=/, without Domain (ADR-0026 scenario 3).
	r = adminCall(t, browser, "POST", origin+"/api/v1/sessions", map[string]string{"Origin": origin},
		map[string]any{"username": "admin", "password": adminPassword, "web": true})
	if r.status != 201 {
		t.Fatalf("web login: %d %v", r.status, r.body)
	}
	cookies := r.header.Values("Set-Cookie")
	if len(cookies) != 1 {
		t.Fatalf("Set-Cookie %q", cookies)
	}
	attributes := strings.Split(cookies[0], "; ")
	set := map[string]bool{}
	for _, a := range attributes[1:] {
		set[a] = true
	}
	if !strings.HasPrefix(attributes[0], "__Host-mimas_session=") || len(set) != 4 ||
		!set["Path=/"] || !set["HttpOnly"] || !set["Secure"] || !set["SameSite=Strict"] {
		t.Fatalf("cookie %q", cookies[0])
	}

	// A Bearer session through the admin listener (the API test client).
	admin := client{t: t, base: origin, hc: browser}
	session := admin.login("admin", adminPassword, &phone{})
	admin.must(200, "GET", "/api/v1/whoami", session, nil)

	// Another Host on the admin listener is refused before the session.
	r = adminCall(t, browser, "GET", origin+"/api/v1/whoami", map[string]string{"Host": adminAddress, "Authorization": "Bearer " + session}, nil)
	if r.status != 403 || r.body["error"] != "host_not_allowed" {
		t.Fatalf("whoami under Host %s: %d %v", adminAddress, r.status, r.body)
	}

	// Integration: an API token works on `listen` and not on the admin
	// listener; a session does not work on `listen`.
	_, token := issueToken(t, database.OwnerURL, "admin", "billing", "billing", "entitlements:read")
	integration.must(200, "GET", "/api/v1/entitlements", token, nil)
	integration.must(401, "GET", "/api/v1/whoami", session, nil)
	if r := adminCall(t, browser, "GET", origin+"/api/v1/entitlements", map[string]string{"Authorization": "Bearer " + token}, nil); r.status != 404 {
		t.Fatalf("entitlements on the admin listener: %d %v", r.status, r.body)
	}
	if r := adminCall(t, browser, "GET", origin+"/api/v1/whoami", map[string]string{"Authorization": "Bearer " + token}, nil); r.status != 401 {
		t.Fatalf("a token on the admin listener: %d %v", r.status, r.body)
	}

	// The admin listener does not speak plain HTTP.
	resp, err := (&http.Client{Timeout: 5 * time.Second}).Get("http://" + adminAddress + "/api/v1/whoami")
	if err == nil {
		data, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		if resp.StatusCode != http.StatusBadRequest || strings.Contains(string(data), "{") {
			t.Fatalf("plain HTTP to the admin listener: %d %s", resp.StatusCode, data)
		}
	}

	// A renewed certificate is served without a restart.
	renewed := adminCertificate(t, certFile, keyFile, 2, 0o600)
	fresh := browserClient(adminAddress, renewed)
	r = adminCall(t, fresh, "GET", origin+"/api/v1/whoami", map[string]string{"Authorization": "Bearer " + session}, nil)
	if r.status != 200 || r.tls.PeerCertificates[0].SerialNumber.Int64() != 2 {
		t.Fatalf("after renewal: %d, serial %v", r.status, r.tls.PeerCertificates[0].SerialNumber)
	}

	// The admin listener has its own connection limit (16 here), before TLS.
	for _, hc := range []*http.Client{browser, fresh} {
		hc.CloseIdleConnections()
	}
	held := hold(t, adminAddress, 16)
	if !closedAtOnce(t, adminAddress) {
		t.Fatal("the admin listener accepted a connection over its max_connections")
	}
	for _, c := range held {
		_ = c.Close()
	}

	p.stop(t)
	log := p.output.String()
	for _, want := range []string{"admin listener", "admin certificate reloaded", "listener=admin",
		"integration addresses are not restricted"} {
		if !strings.Contains(log, want) {
			t.Fatalf("the log has no %q:\n%s", want, log)
		}
	}
	for _, secret := range []string{session, token, adminPassword, strings.TrimSpace(string(setupToken))} {
		if strings.Contains(log, secret) {
			t.Fatal("the panel log contains a secret")
		}
	}
}

// Without an `admin` block every route stays on `listen` as in A1, and the
// panel says so in its log.
func TestServeWithoutAnAdminBlockWarns(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("the panel runs on Linux")
	}
	database := dbtest.Fresh(t)
	binary := build(t)
	listen := freePort(t)
	cfg := settings(t, database, listen)
	migrate(t, binary, cfg)
	p := start(t, binary, cfg)
	p.ready(t, listen)
	client{t: t, base: "http://" + listen}.must(401, "GET", "/api/v1/whoami", "", nil)
	p.stop(t)
	if !strings.Contains(p.output.String(), "no admin block in the settings") {
		t.Fatalf("no warning:\n%s", p.output)
	}
}
