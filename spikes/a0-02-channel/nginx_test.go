package channel

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func certificateFiles(t *testing.T, dir, name string, certificate tls.Certificate) (string, string) {
	t.Helper()
	var chain []byte
	for _, der := range certificate.Certificate {
		chain = append(chain, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})...)
	}
	key, err := x509.MarshalPKCS8PrivateKey(certificate.PrivateKey)
	if err != nil {
		t.Fatal(err)
	}
	certPath, keyPath := filepath.Join(dir, name+".crt"), filepath.Join(dir, name+".key")
	if err := os.WriteFile(certPath, chain, 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(keyPath, pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: key}), 0600); err != nil {
		t.Fatal(err)
	}
	return certPath, keyPath
}
func rootFile(t *testing.T, dir, name string, ca *CA) string {
	t.Helper()
	path := filepath.Join(dir, name+".pem")
	if err := os.WriteFile(path, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: ca.Cert.Raw}), 0600); err != nil {
		t.Fatal(err)
	}
	return path
}

func TestNginxMTLSProxyCannotSelectAnotherNodeByHeader(t *testing.T) {
	binary := os.Getenv("MIMAS_NGINX_BIN")
	if binary == "" || runtime.GOOS != "linux" {
		if os.Getenv("MIMAS_NGINX_REQUIRED") == "1" {
			t.Fatal("required nginx binary unavailable")
		}
		t.Skip("set MIMAS_NGINX_BIN for real nginx integration")
	}
	version, err := exec.Command(binary, "-v").CombinedOutput()
	if err != nil {
		t.Fatal("nginx version command failed")
	}
	h := newHarness(t, PanelConfig{})
	proxyCA, err := NewCA("A0 private upstream CA", time.Now())
	if err != nil {
		t.Fatal(err)
	}
	proxyCert, proxyIdentity := proxyLeaf(t, proxyCA, "nginx-gateway")
	gateway, err := TrustedProxyHandler(h.panel.Handler(), h.ca.Pool(), PayloadChecksum(proxyIdentity.Raw))
	if err != nil {
		t.Fatal(err)
	}
	backendCert, err := proxyCA.IssueServer([]string{"gateway.test"}, time.Now())
	if err != nil {
		t.Fatal(err)
	}
	var upstreamConnections atomic.Int64
	backend := httptest.NewUnstartedServer(gateway)
	backend.EnableHTTP2 = true
	backend.TLS = ServerTLS(proxyCA, backendCert)
	backend.TLS.ClientAuth = tls.RequireAndVerifyClientCert
	backend.Config.ErrorLog = log.New(io.Discard, "", 0)
	backend.Config.ConnState = func(_ net.Conn, state http.ConnState) {
		if state == http.StateNew {
			upstreamConnections.Add(1)
		}
	}
	backend.StartTLS()
	defer backend.Close()
	wrongNameCert, err := proxyCA.IssueServer([]string{"wrong-upstream.test"}, time.Now())
	if err != nil {
		t.Fatal(err)
	}
	wrongBackend := httptest.NewUnstartedServer(gateway)
	wrongBackend.TLS = ServerTLS(proxyCA, wrongNameCert)
	wrongBackend.TLS.ClientAuth = tls.RequireAndVerifyClientCert
	wrongBackend.Config.ErrorLog = log.New(io.Discard, "", 0)
	wrongBackend.StartTLS()
	defer wrongBackend.Close()
	private := t.TempDir()
	frontCert, err := h.ca.IssueServer([]string{"panel.test"}, time.Now())
	if err != nil {
		t.Fatal(err)
	}
	frontCRT, frontKEY := certificateFiles(t, private, "front", frontCert)
	proxyCRT, proxyKEY := certificateFiles(t, private, "proxy", proxyCert)
	nodeRoot, upstreamRoot := rootFile(t, private, "node-ca", h.ca), rootFile(t, private, "proxy-ca", proxyCA)
	reservation, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	frontAddress := reservation.Addr().String()
	reservation.Close()
	configuration := fmt.Sprintf(`daemon off;
master_process off;
pid %q;
error_log %q warn;
events { worker_connections 128; }
http {
 access_log off;
 client_body_temp_path %q;
 proxy_temp_path %q;
 fastcgi_temp_path %q;
 uwsgi_temp_path %q;
 scgi_temp_path %q;
 upstream mimas_backend { server %s; keepalive 8; }
 upstream rejected_backend { server %s; }
 server {
  listen %s ssl http2;
  ssl_protocols TLSv1.3;
  ssl_certificate %q;
  ssl_certificate_key %q;
  ssl_client_certificate %q;
  ssl_verify_client optional;
   proxy_http_version 1.1;
   proxy_set_header Connection "";
   proxy_buffering off;
   proxy_request_buffering off;
   proxy_ssl_verify on;
   proxy_ssl_server_name on;
   proxy_ssl_name gateway.test;
   proxy_ssl_trusted_certificate %q;
   proxy_ssl_certificate %q;
   proxy_ssl_certificate_key %q;
   proxy_set_header X-Mimas-Node-Cert $ssl_client_escaped_cert;
   proxy_set_header X-Node-ID "";
   proxy_set_header X-Forwarded-Client-Cert "";
  location = /v1/stream { return 505; }
  location = /probe/untrusted-upstream { proxy_pass https://rejected_backend/v1/poll; }
  location / {
   proxy_pass https://mimas_backend;
  }
 }
}
`, filepath.Join(private, "nginx.pid"), filepath.Join(private, "nginx-error.log"), filepath.Join(private, "body"), filepath.Join(private, "proxy-temp"), filepath.Join(private, "fastcgi"), filepath.Join(private, "uwsgi"), filepath.Join(private, "scgi"), strings.TrimPrefix(backend.URL, "https://"), strings.TrimPrefix(wrongBackend.URL, "https://"), frontAddress, frontCRT, frontKEY, nodeRoot, upstreamRoot, proxyCRT, proxyKEY)
	configPath := filepath.Join(private, "nginx.conf")
	if err := os.WriteFile(configPath, []byte(configuration), 0600); err != nil {
		t.Fatal(err)
	}
	if output, err := exec.Command(binary, "-t", "-e", "stderr", "-p", private+"/", "-c", configPath).CombinedOutput(); err != nil {
		t.Fatalf("private nginx config refused: %s", output)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	process := exec.CommandContext(ctx, binary, "-e", "stderr", "-p", private+"/", "-c", configPath)
	var processLog bytes.Buffer
	process.Stderr = &processLog
	if err := process.Start(); err != nil {
		t.Fatal("nginx start failed")
	}
	defer func() { cancel(); process.Wait() }()
	ready := false
	for i := 0; i < 100; i++ {
		connection, err := net.DialTimeout("tcp", frontAddress, 20*time.Millisecond)
		if err == nil {
			connection.Close()
			ready = true
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	if !ready {
		t.Fatalf("nginx did not listen: %s", processLog.String())
	}
	frontURL := "https://" + frontAddress
	newFrontNode := func(id string) *node {
		if err := h.reg.CreateNode(id); err != nil {
			t.Fatal(err)
		}
		token, err := h.reg.IssueToken(id, time.Minute)
		if err != nil {
			t.Fatal(err)
		}
		cert, pool, err := EnrollNode(ctx, frontURL, "panel.test", token, h.ca.Fingerprint())
		if err != nil {
			t.Fatal("enrollment through nginx failed")
		}
		public, _, err := ed25519.GenerateKey(rand.Reader)
		if err != nil {
			t.Fatal(err)
		}
		n := &node{id: id}
		agent, err := NewAgent(AgentConfig{NodeID: id, Store: &MemStore{}, RecoveryPub: public, MaxSkew: 2 * time.Minute, Handlers: map[string]Handler{"apply_access_delta": func(c Command, state *NodeState) error {
			n.mu.Lock()
			n.applied = append(n.applied, c.CommandID)
			n.mu.Unlock()
			state.AccessStateVersion++
			return nil
		}}})
		if err != nil {
			t.Fatal(err)
		}
		n.client = &NodeClient{BaseURL: frontURL, HTTP: ControlHTTPClient(cert, pool, "panel.test"), Agent: agent, NodeID: id, HeartbeatInterval: 20 * time.Millisecond}
		return n
	}
	a, b := newFrontNode("node-a"), newFrontNode("node-b")
	defer a.client.Close()
	defer b.client.Close()
	if err := a.client.Stream(ctx); !errors.Is(err, ErrStreamUnsupported) {
		t.Fatalf("known nginx HTTP/1.1 upstream did not select polling: %v", err)
	}
	ids := append(h.enqueue(a.id, 10), h.enqueue(b.id, 10)...)
	workers, stopWorkers := context.WithCancel(ctx)
	done := make(chan error, 2)
	for _, n := range []*node{a, b} {
		go func(n *node) { done <- n.client.Run(workers, RunConfig{PollInterval: 10 * time.Millisecond}) }(n)
	}
	waitFor(t, "nginx polling applied both node queues", h.allIn(ids, StateApplied))
	stopWorkers()
	<-done
	<-done
	if len(a.appliedIDs()) != 10 || len(b.appliedIDs()) != 10 {
		t.Fatal("nginx cross-node delivery or repeated execution")
	}
	bCert := b.client.HTTP.Transport.(*http.Transport).TLSClientConfig.Certificates[0].Certificate[0]
	body, _ := json.Marshal(pollRequest{Hello: b.client.hello()})
	request, _ := http.NewRequestWithContext(ctx, "POST", frontURL+"/v1/poll", bytes.NewReader(body))
	request.Header.Set(ProxyCertificateHeader, escapedCertificate(bCert))
	request.Header.Set("X-Node-ID", b.id)
	request.Header.Set("X-Forwarded-Client-Cert", escapedCertificate(bCert))
	response, err := a.client.HTTP.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	response.Body.Close()
	if response.ProtoMajor != 2 || response.TLS == nil || response.TLS.Version != tls.VersionTLS13 {
		t.Fatal("front TLS 1.3/HTTP2 not negotiated")
	}
	if response.StatusCode != 403 {
		t.Fatal("client certificate header selected another node")
	}
	aBody, _ := json.Marshal(pollRequest{Hello: a.client.hello()})
	request, _ = http.NewRequestWithContext(ctx, "POST", frontURL+"/probe/untrusted-upstream", bytes.NewReader(aBody))
	response, err = a.client.HTTP.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	response.Body.Close()
	if response.StatusCode != 502 {
		t.Fatal("nginx accepted upstream certificate with wrong server name")
	}
	bare := &http.Client{Transport: &http.Transport{ForceAttemptHTTP2: true, TLSClientConfig: &tls.Config{RootCAs: h.ca.Pool(), ServerName: "panel.test", MinVersion: tls.VersionTLS13}}}
	defer bare.CloseIdleConnections()
	request, _ = http.NewRequestWithContext(ctx, "POST", frontURL+"/v1/poll", bytes.NewReader(body))
	request.Header.Set(ProxyCertificateHeader, escapedCertificate(bCert))
	response, err = bare.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	response.Body.Close()
	if response.StatusCode < 400 {
		t.Fatal("header without front client certificate was accepted")
	}
	upstreamBare := &http.Client{Transport: &http.Transport{ForceAttemptHTTP2: true, TLSClientConfig: &tls.Config{RootCAs: proxyCA.Pool(), ServerName: "gateway.test", MinVersion: tls.VersionTLS13}}}
	defer upstreamBare.CloseIdleConnections()
	request, _ = http.NewRequestWithContext(ctx, "POST", backend.URL+"/v1/poll", bytes.NewReader(body))
	request.Header.Set(ProxyCertificateHeader, escapedCertificate(bCert))
	response, err = upstreamBare.Do(request)
	if err == nil {
		response.Body.Close()
		t.Fatal("direct upstream request worked without proxy certificate")
	}
	if err := h.reg.Revoke(a.id); err != nil {
		t.Fatal(err)
	}
	if _, err := a.client.PollOnce(ctx, nil); !errors.Is(err, ErrUnauthorized) {
		t.Fatal("revoked node remained authorized behind nginx")
	}
	result := map[string]any{"nginx_version": strings.TrimSpace(string(version)), "frontend_http2": true, "upstream_mtls": true, "transport": "HTTPS polling; stream explicitly 505 on nginx 1.24 HTTP/1.1 upstream", "nodes": 2, "applied": 20, "executions": 20, "identity_header_injection_rejected": true, "missing_front_certificate_rejected": true, "direct_upstream_without_proxy_rejected": true, "revoked_node_rejected": true, "wrong_upstream_name_rejected": true, "upstream_connections": upstreamConnections.Load()}
	result["go_version"], result["source_commit"] = runtime.Version(), os.Getenv("GITHUB_SHA")
	binaryData, err := os.ReadFile(binary)
	if err != nil {
		t.Fatal("cannot hash nginx binary")
	}
	result["nginx_binary_sha256"] = PayloadChecksum(binaryData)
	if path := os.Getenv("MIMAS_NGINX_REPORT"); path != "" {
		data, _ := json.MarshalIndent(result, "", "  ")
		if err := os.WriteFile(path, append(data, '\n'), 0600); err != nil {
			t.Fatal(err)
		}
	}
	t.Logf("nginx integration: %s; two nodes, 20 commands, injected identity/missing cert/direct upstream/revocation all refused", strings.TrimSpace(string(version)))
}
