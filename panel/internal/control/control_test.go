package control

import (
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/ed25519"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"io"
	"log/slog"
	"net"
	"net/http"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/accessstate"
	"github.com/1mishots/mimas/panel/internal/api"
	"github.com/1mishots/mimas/panel/internal/commands"
	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/leases"
	"github.com/1mishots/mimas/panel/internal/nodes"
	"github.com/1mishots/mimas/panel/internal/pki"
	"github.com/1mishots/mimas/panel/internal/schema"
	"github.com/1mishots/mimas/panel/internal/server"
	"github.com/1mishots/mimas/panel/internal/usage"
)

// ADR-0019 over real TLS 1.3: enrollment, mTLS identity from the certificate
// only, the current certificate checked on every request.

type logBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *logBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *logBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

type env struct {
	t     *testing.T
	addr  string
	ca    *pki.CA
	store *nodes.Store
	cmds  *commands.Store
	logs  *logBuffer
	pool  *pgxpool.Pool
	owner string // the schema owner's URL: what only restore or migrate may do
	// recovery is the recovery public key every enrolled node receives.
	recovery ed25519.PublicKey
	// recoveryPrivate signs EpochAdvances, as the owner's offline key would.
	recoveryPrivate ed25519.PrivateKey
}

func testCtx(t *testing.T) context.Context {
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	t.Cleanup(cancel)
	return ctx
}

func newEnv(t *testing.T) *env {
	t.Helper()
	return newEnvTiming(t, DefaultTiming)
}

// newEnvTiming serves the control handler with the production server
// settings (server.New); adjust may change them for a test.
func newEnvTiming(t *testing.T, timing Timing, adjust ...func(*http.Server)) *env {
	t.Helper()
	database := dbtest.Fresh(t)
	if _, err := schema.Migrate(testCtx(t), database.OwnerURL); err != nil {
		t.Fatal(err)
	}
	pool, err := db.Open(testCtx(t), database.AppURL)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(pool.Close)
	ca, err := pki.Generate(time.Now())
	if err != nil {
		t.Fatal(err)
	}
	store := nodes.New(pool, ca)
	cfg, err := TLSConfig(ca, []string{"127.0.0.1"})
	if err != nil {
		t.Fatal(err)
	}
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	logs := &logBuffer{}
	cmds := commands.New(pool)
	logger := slog.New(slog.NewJSONHandler(logs, nil))
	// The same wrapping as the panel: access log around the control handler.
	recovery, recoveryPrivate, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	srv := server.New(api.AccessLog(logger, NewHandler(Stores{Nodes: store, Commands: cmds, Access: accessstate.New(pool), Usage: usage.New(pool),
		Leases: leases.New(pool, time.Hour), RecoveryKey: recovery}, logger, timing)))
	for _, f := range adjust {
		f(srv)
	}
	go func() { _ = srv.Serve(tls.NewListener(listener, cfg)) }()
	t.Cleanup(func() { _ = srv.Close() })
	return &env{t: t, addr: listener.Addr().String(), ca: ca, store: store, cmds: cmds, logs: logs, pool: pool, owner: database.OwnerURL,
		recovery: recovery, recoveryPrivate: recoveryPrivate}
}

// client trusts only the panel CA; cert, when set, is the node's identity.
func (e *env) client(cert *tls.Certificate, maxVersion uint16) *http.Client {
	cfg := &tls.Config{RootCAs: e.ca.Pool(), ServerName: "127.0.0.1", MaxVersion: maxVersion}
	if cert != nil {
		cfg.Certificates = []tls.Certificate{*cert}
	}
	return &http.Client{Transport: &http.Transport{TLSClientConfig: cfg}, Timeout: 10 * time.Second}
}

func (e *env) post(c *http.Client, path string, body any) (int, map[string]any) {
	e.t.Helper()
	var reader io.Reader
	switch b := body.(type) {
	case string:
		reader = strings.NewReader(b)
	default:
		data, _ := json.Marshal(b)
		reader = bytes.NewReader(data)
	}
	resp, err := c.Post("https://"+e.addr+path, "application/json", reader)
	if err != nil {
		return -1, map[string]any{"transport_error": err.Error()}
	}
	defer resp.Body.Close()
	var out map[string]any
	_ = json.NewDecoder(resp.Body).Decode(&out)
	return resp.StatusCode, out
}

// enroll performs a node's enrollment over HTTP and returns its TLS identity.
func (e *env) enroll(nodeID string) (tls.Certificate, string) {
	e.t.Helper()
	token, _, err := e.store.IssueEnrollmentToken(testCtx(e.t), nodeID, time.Hour)
	if err != nil {
		e.t.Fatal(err)
	}
	key, csr := nodeKey(e.t)
	status, out := e.post(e.client(nil, 0), "/v1/enroll", map[string]string{"token": token, "csr": base64.StdEncoding.EncodeToString(csr)})
	if status != 200 || out["node_id"] != nodeID || out["ca_fingerprint"] != e.ca.Fingerprint() {
		e.t.Fatalf("enroll: %d %v", status, out)
	}
	block, _ := pem.Decode([]byte(out["certificate"].(string)))
	if block == nil {
		e.t.Fatal("no certificate in the reply")
	}
	return tls.Certificate{Certificate: [][]byte{block.Bytes}, PrivateKey: key}, token
}

func nodeKey(t *testing.T) (*ecdsa.PrivateKey, []byte) {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	csr, err := x509.CreateCertificateRequest(rand.Reader, &x509.CertificateRequest{Subject: pkix.Name{CommonName: "node"}}, key)
	if err != nil {
		t.Fatal(err)
	}
	return key, csr
}

func (e *env) node(name string) string {
	e.t.Helper()
	n, err := e.store.CreateNode(testCtx(e.t), name)
	if err != nil {
		e.t.Fatal(err)
	}
	return n.ID
}

func TestEnrollThenHelloAndHeartbeatOverMutualTLS(t *testing.T) {
	e := newEnv(t)
	id := e.node("eu-1")
	cert, token := e.enroll(id)
	c := e.client(&cert, 0)
	status, out := e.post(c, "/v1/hello", map[string]any{"control_epoch": 1, "protocol_versions": []int{1}, "agent_version": "0.1.0"})
	if status != 200 || out["protocol_version"].(float64) != 1 || out["node_id"] != id {
		t.Fatalf("hello: %d %v", status, out)
	}
	status, out = e.post(c, "/v1/heartbeat", map[string]any{"node_id": id, "protocol_version": 1, "agent_version": "0.1.0"})
	if status != 200 {
		t.Fatalf("heartbeat: %d %v", status, out)
	}
	list, _ := e.store.List(testCtx(t), "", 1000)
	if len(list) != 1 || !list[0].Online || list[0].AgentVersion != "0.1.0" {
		t.Fatalf("node after heartbeat: %+v", list)
	}
	if strings.Contains(e.logs.String(), token) || strings.Contains(e.logs.String(), token[len("mimas_enroll_"):]) {
		t.Fatal("enrollment token in the log")
	}
}

func TestEveryRequestNeedsTheCurrentCertificate(t *testing.T) {
	e := newEnv(t)
	id := e.node("eu-1")
	cert, _ := e.enroll(id)
	body := map[string]any{"protocol_version": 1, "agent_version": "0.1.0"}
	if status, _ := e.post(e.client(nil, 0), "/v1/heartbeat", body); status != 401 {
		t.Fatalf("heartbeat without a certificate: %d", status)
	}
	c := e.client(&cert, 0) // one client: the revocation is seen on a kept-alive connection
	if status, _ := e.post(c, "/v1/heartbeat", body); status != 200 {
		t.Fatalf("current certificate: %d", status)
	}
	if err := e.store.RevokeCertificate(testCtx(t), id); err != nil {
		t.Fatal(err)
	}
	if status, _ := e.post(c, "/v1/heartbeat", body); status != 401 {
		t.Fatalf("revoked certificate on an open connection: %d", status)
	}
	// A stream is refused before it opens, not opened and then closed: the
	// in-transaction guard (Codex review of PR #26) would only close it.
	if status, _ := e.post(c, "/v1/stream", ""); status != 401 {
		t.Fatalf("revoked certificate opening a stream: %d", status)
	}
	fresh, _ := e.enroll(id)
	if status, _ := e.post(c, "/v1/heartbeat", body); status != 401 {
		t.Fatalf("replaced certificate: %d", status)
	}
	if status, _ := e.post(e.client(&fresh, 0), "/v1/heartbeat", body); status != 200 {
		t.Fatalf("new certificate: %d", status)
	}
}

func TestCertificateFromAnotherCAFailsTheHandshake(t *testing.T) {
	e := newEnv(t)
	id := e.node("eu-1")
	other, err := pki.Generate(time.Now())
	if err != nil {
		t.Fatal(err)
	}
	key, csr := nodeKey(t)
	foreign, err := other.SignNodeCSR(csr, id, time.Now(), time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	status, out := e.post(e.client(&tls.Certificate{Certificate: [][]byte{foreign.Raw}, PrivateKey: key}, 0), "/v1/heartbeat",
		map[string]any{"protocol_version": 1, "agent_version": "0.1.0"})
	if status != -1 {
		t.Fatalf("foreign CA certificate: %d %v", status, out)
	}
}

func TestANodeCannotSpeakForAnother(t *testing.T) {
	e := newEnv(t)
	a, b := e.node("eu-1"), e.node("eu-2")
	cert, _ := e.enroll(a)
	for path, body := range map[string]map[string]any{
		"/v1/hello":     {"node_id": b, "control_epoch": 1, "protocol_versions": []int{1}, "agent_version": "0.1.0"},
		"/v1/heartbeat": {"node_id": b, "protocol_version": 1, "agent_version": "0.1.0"},
	} {
		if status, _ := e.post(e.client(&cert, 0), path, body); status != 403 {
			t.Fatalf("%s with another node id: %d", path, status)
		}
	}
	list, _ := e.store.List(testCtx(t), "", 1000)
	for _, n := range list {
		if n.LastSeenAt != nil {
			t.Fatalf("a refused message marked %s as seen", n.Name)
		}
	}
}

func TestProtocolVersionIsNegotiated(t *testing.T) {
	e := newEnv(t)
	cert, _ := e.enroll(e.node("eu-1"))
	c := e.client(&cert, 0)
	if status, out := e.post(c, "/v1/hello", map[string]any{"control_epoch": 1, "protocol_versions": []int{2, 1}, "agent_version": "0.2.0"}); status != 200 || out["protocol_version"].(float64) != 1 {
		t.Fatalf("hello [2 1]: %d %v", status, out)
	}
	if status, out := e.post(c, "/v1/hello", map[string]any{"control_epoch": 1, "protocol_versions": []int{2, 3}, "agent_version": "0.3.0"}); status != 426 || out["error"] != "unsupported_protocol" {
		t.Fatalf("hello [2 3]: %d %v", status, out)
	}
	if status, _ := e.post(c, "/v1/heartbeat", map[string]any{"protocol_version": 2, "agent_version": "0.2.0"}); status != 426 {
		t.Fatalf("heartbeat with an unsupported version: %d", status)
	}
}

func TestEnrollEndpointRefusesBadRequestsWithoutSpendingTheToken(t *testing.T) {
	e := newEnv(t)
	id := e.node("eu-1")
	token, _, _ := e.store.IssueEnrollmentToken(testCtx(t), id, time.Hour)
	c := e.client(nil, 0)
	if status, _ := e.post(c, "/v1/enroll", map[string]string{"token": "mimas_enroll_" + strings.Repeat("A", 43), "csr": "AA=="}); status != 401 {
		t.Fatalf("unknown token: %d", status)
	}
	if status, _ := e.post(c, "/v1/enroll", map[string]string{"token": token, "csr": "bm90IGEgY3Ny"}); status != 400 {
		t.Fatalf("bad CSR: %d", status)
	}
	if status, _ := e.post(c, "/v1/enroll", map[string]string{"token": token, "csr": "%%%"}); status != 400 {
		t.Fatalf("CSR not base64: %d", status)
	}
	if status, _ := e.post(c, "/v1/enroll", `{"token":"`+token+`","csr":"AA==","node_id":"x"}`); status != 400 {
		t.Fatalf("unknown field: %d", status)
	}
	if status, _ := e.post(c, "/v1/enroll", `{"token":"`+token+`","csr":"`+strings.Repeat("A", 70000)+`"}`); status != 413 {
		t.Fatalf("huge body: %d", status)
	}
	_, csr := nodeKey(t)
	if status, out := e.post(c, "/v1/enroll", map[string]string{"token": token, "csr": base64.StdEncoding.EncodeToString(csr)}); status != 200 {
		t.Fatalf("token spent by refused requests: %d %v", status, out)
	}
}

func TestOnlyTLS13IsAccepted(t *testing.T) {
	e := newEnv(t)
	if status, _ := e.post(e.client(nil, tls.VersionTLS12), "/v1/enroll", map[string]string{}); status != -1 {
		t.Fatalf("TLS 1.2 connection: %d", status)
	}
}
