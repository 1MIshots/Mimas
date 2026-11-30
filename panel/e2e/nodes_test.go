package e2e

import (
	"bytes"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"encoding/pem"
	"fmt"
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

// Step 5a with the real binary (ADR-0019): init-ca, the control endpoint
// beside the API, a node created by the administrator, enrollment over TLS
// with the pinned CA, hello and heartbeat over mutual TLS, revocation that
// holds after a restart, and no enrollment token in any output.
func TestNodeEnrollmentWithTheRealBinary(t *testing.T) {
	if runtime.GOOS == "windows" {
		t.Skip("the panel runs on Linux")
	}
	databaseURL := dbtest.FreshDatabase(t)
	binary := build(t)
	listen, controlListen := freePort(t), freePort(t)
	dir := t.TempDir()
	secret := filepath.Join(dir, "database-url")
	if err := os.WriteFile(secret, []byte(databaseURL+"\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	keyFile, certFile := filepath.Join(dir, "node-ca.key"), filepath.Join(dir, "node-ca.crt")
	cfg := filepath.Join(dir, "panel.json")
	body := fmt.Sprintf(`{"listen":%q,"database_url_file":%q,"authorization_lease_ttl":"1h","shutdown_timeout":"5s",
		"control":{"listen":%q,"ca_key_file":%q,"ca_cert_file":%q,"server_names":["127.0.0.1"]}}`, listen, secret, controlListen, keyFile, certFile)
	if err := os.WriteFile(cfg, []byte(body), 0o600); err != nil {
		t.Fatal(err)
	}
	migrate(t, binary, cfg)

	out, err := exec.Command(binary, "init-ca", "-config", cfg).CombinedOutput()
	if err != nil {
		t.Fatalf("init-ca: %v\n%s", err, out)
	}
	if info, _ := os.Stat(keyFile); info.Mode().Perm() != 0o600 {
		t.Fatalf("CA key mode %v", info.Mode().Perm())
	}
	certPEM, _ := os.ReadFile(certFile)
	block, _ := pem.Decode(certPEM)
	sum := sha256.Sum256(block.Bytes)
	pin := hex.EncodeToString(sum[:])
	if !strings.Contains(string(out), pin) {
		t.Fatalf("init-ca did not print the fingerprint: %s", out)
	}
	if again, err := exec.Command(binary, "init-ca", "-config", cfg).CombinedOutput(); err == nil {
		t.Fatalf("init-ca overwrote the CA: %s", again)
	}

	tokenFile := filepath.Join(dir, "setup-token")
	if out, err := exec.Command(binary, "setup-token", "-config", cfg, "-out", tokenFile).CombinedOutput(); err != nil {
		t.Fatalf("setup-token: %v\n%s", err, out)
	}
	setupToken, _ := os.ReadFile(tokenFile)
	first := start(t, binary, cfg)
	first.ready(t, listen)
	c := client{t: t, base: "http://" + listen}
	const password = "a long administrator passphrase"
	c.must(201, "POST", "/api/v1/setup", "", map[string]string{"setup_token": strings.TrimSpace(string(setupToken)), "username": "admin", "password": password})
	session := c.must(201, "POST", "/api/v1/sessions", "", map[string]string{"username": "admin", "password": password})["token"].(string)
	nodeID := c.must(201, "POST", "/api/v1/nodes", session, map[string]string{"name": "eu-1"})["id"].(string)
	issued := c.must(201, "POST", "/api/v1/nodes/"+nodeID+"/enrollment-tokens", session, map[string]string{"expires_in": "1h"})
	enrollToken := issued["token"].(string)
	if issued["ca_fingerprint"] != pin {
		t.Fatalf("fingerprint shown to the administrator %v, CA file %s", issued["ca_fingerprint"], pin)
	}

	// The node trusts only the pinned CA from its first connection on.
	caPool := x509.NewCertPool()
	caPool.AppendCertsFromPEM(certPEM)
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	csr, _ := x509.CreateCertificateRequest(rand.Reader, &x509.CertificateRequest{Subject: pkix.Name{CommonName: "eu-1"}}, key)
	nodeHTTP := func(cert *tls.Certificate) *http.Client {
		tc := &tls.Config{RootCAs: caPool, ServerName: "127.0.0.1"}
		if cert != nil {
			tc.Certificates = []tls.Certificate{*cert}
		}
		return &http.Client{Transport: &http.Transport{TLSClientConfig: tc, ForceAttemptHTTP2: true}, Timeout: 10 * time.Second}
	}
	post := func(hc *http.Client, path string, body any) (int, map[string]any) {
		data, _ := json.Marshal(body)
		resp, err := hc.Post("https://"+controlListen+path, "application/json", bytes.NewReader(data))
		if err != nil {
			t.Fatalf("%s: %v", path, err)
		}
		defer resp.Body.Close()
		// ADR-0007: the real binary speaks HTTP/2 on the control endpoint.
		if resp.ProtoMajor != 2 || resp.TLS == nil || resp.TLS.NegotiatedProtocol != "h2" {
			t.Fatalf("%s over %s, ALPN %q; want HTTP/2", path, resp.Proto, resp.TLS.NegotiatedProtocol)
		}
		var out map[string]any
		_ = json.NewDecoder(resp.Body).Decode(&out)
		return resp.StatusCode, out
	}
	status, enrolled := post(nodeHTTP(nil), "/v1/enroll", map[string]string{"token": enrollToken, "csr": base64.StdEncoding.EncodeToString(csr)})
	if status != 200 || enrolled["node_id"] != nodeID {
		t.Fatalf("enroll: %d %v", status, enrolled)
	}
	if status, _ := post(nodeHTTP(nil), "/v1/enroll", map[string]string{"token": enrollToken, "csr": base64.StdEncoding.EncodeToString(csr)}); status != 401 {
		t.Fatalf("enrollment token reused: %d", status)
	}
	leaf, _ := pem.Decode([]byte(enrolled["certificate"].(string)))
	identity := tls.Certificate{Certificate: [][]byte{leaf.Bytes}, PrivateKey: key}
	if status, hello := post(nodeHTTP(&identity), "/v1/hello", map[string]any{"protocol_versions": []int{1}, "agent_version": "0.1.0"}); status != 200 || hello["protocol_version"].(float64) != 1 {
		t.Fatalf("hello: %d %v", status, hello)
	}
	if status, _ := post(nodeHTTP(&identity), "/v1/heartbeat", map[string]any{"protocol_version": 1, "agent_version": "0.1.0"}); status != 200 {
		t.Fatalf("heartbeat: %d", status)
	}
	listed := c.must(200, "GET", "/api/v1/nodes", session, nil)["nodes"].([]any)[0].(map[string]any)
	if listed["online"] != true || listed["certificate"] == nil {
		t.Fatalf("node after heartbeat: %v", listed)
	}
	c.must(204, "DELETE", "/api/v1/nodes/"+nodeID+"/certificate", session, nil)
	if status, _ := post(nodeHTTP(&identity), "/v1/heartbeat", map[string]any{"protocol_version": 1, "agent_version": "0.1.0"}); status != 401 {
		t.Fatalf("revoked node: %d", status)
	}
	first.stop(t)

	second := start(t, binary, cfg)
	second.ready(t, listen)
	if status, _ := post(nodeHTTP(&identity), "/v1/heartbeat", map[string]any{"protocol_version": 1, "agent_version": "0.1.0"}); status != 401 {
		t.Fatalf("revoked node after restart: %d", status)
	}
	second.stop(t)

	logs := first.output.String() + second.output.String() + string(out)
	if !strings.Contains(logs, "node control endpoint listening") || !strings.Contains(logs, "path=/v1/enroll") {
		t.Fatalf("control endpoint logs missing:\n%s", logs)
	}
	for _, secret := range []string{enrollToken, enrollToken[len("mimas_enroll_"):], password, session} {
		if strings.Contains(logs, secret) {
			t.Fatalf("panel output holds a secret:\n%s", logs)
		}
	}
	keyPEM, _ := os.ReadFile(keyFile)
	if strings.Contains(logs, strings.TrimSpace(string(keyPEM))) {
		t.Fatal("the CA key appears in the output")
	}
	t.Logf("CA %s…; node enrolled once, hello and heartbeat over mutual TLS, revocation held after restart", pin[:16])
}
