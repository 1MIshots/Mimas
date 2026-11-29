package channel

import (
	"bytes"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"net/http"
	"net/http/httptest"
	"net/url"
	"testing"
	"time"
)

const proxyCertificateHeader = "X-Mimas-Node-Cert"

func proxyLeaf(t *testing.T, ca *CA, id string) (tls.Certificate, *x509.Certificate) {
	t.Helper()
	key, csr, err := NewNodeKey()
	if err != nil {
		t.Fatal(err)
	}
	leaf, err := ca.SignNodeCSR(csr, id, time.Now(), time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	return tls.Certificate{Certificate: [][]byte{leaf.Raw}, PrivateKey: key, Leaf: leaf}, leaf
}
func escapedCertificate(der []byte) string {
	return url.QueryEscape(string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})))
}

func TestTrustedProxyForwardsOnlyVerifiedNodeIdentity(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	node := h.enroll("node-a")
	bNode := h.enroll("node-b")
	h.enqueue("node-a", 1)
	h.enqueue("node-b", 1)
	proxyCA, err := NewCA("A0 private proxy CA", time.Now())
	if err != nil {
		t.Fatal(err)
	}
	proxyCert, proxyLeaf := proxyLeaf(t, proxyCA, "proxy-gateway")
	handler, err := TrustedProxyHandler(h.panel.Handler(), h.ca.Pool(), PayloadChecksum(proxyLeaf.Raw))
	if err != nil {
		t.Fatal(err)
	}
	serverCert, err := proxyCA.IssueServer([]string{"gateway.test"}, time.Now())
	if err != nil {
		t.Fatal(err)
	}
	server := httptest.NewUnstartedServer(handler)
	server.EnableHTTP2 = true
	server.TLS = ServerTLS(proxyCA, serverCert)
	server.TLS.ClientAuth = tls.RequireAndVerifyClientCert
	server.StartTLS()
	defer server.Close()
	client := ControlHTTPClient(proxyCert, proxyCA.Pool(), "gateway.test")
	defer client.CloseIdleConnections()
	leafDER := node.client.HTTP.Transport.(*http.Transport).TLSClientConfig.Certificates[0].Certificate[0]
	body, _ := json.Marshal(pollRequest{Hello: node.client.hello()})
	req, _ := http.NewRequest("POST", server.URL+"/v1/poll", bytes.NewReader(body))
	req.Header.Set(proxyCertificateHeader, escapedCertificate(leafDER))
	req.Header.Set("X-Node-ID", "node-b")
	resp, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		t.Fatalf("trusted proxy did not forward verified node: HTTP %d", resp.StatusCode)
	}
	var result pollResponse
	if err := json.NewDecoder(resp.Body).Decode(&result); err != nil {
		t.Fatal(err)
	}
	if len(result.Commands) != 1 || result.Commands[0].NodeID != "node-a" {
		t.Fatal("identity header selected another node")
	}
	bDER := bNode.client.HTTP.Transport.(*http.Transport).TLSClientConfig.Certificates[0].Certificate[0]
	body, _ = json.Marshal(pollRequest{Hello: bNode.client.hello()})
	req, _ = http.NewRequest("POST", server.URL+"/v1/poll", bytes.NewReader(body))
	req.Header.Set(proxyCertificateHeader, escapedCertificate(bDER))
	second, err := client.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer second.Body.Close()
	if second.StatusCode != 200 {
		t.Fatal("proxy connection retained first node identity")
	}
	var next pollResponse
	if err := json.NewDecoder(second.Body).Decode(&next); err != nil {
		t.Fatal(err)
	}
	if len(next.Commands) != 1 || next.Commands[0].NodeID != "node-b" {
		t.Fatal("second proxied node saw first node queue")
	}
}

func TestProxyBoundaryRejectsAnotherProxyAndBadNodeCertificate(t *testing.T) {
	nodeCA, err := NewCA("node root", time.Now())
	if err != nil {
		t.Fatal(err)
	}
	proxyCA, err := NewCA("proxy root", time.Now())
	if err != nil {
		t.Fatal(err)
	}
	_, allowed := proxyLeaf(t, proxyCA, "allowed-proxy")
	_, other := proxyLeaf(t, proxyCA, "other-proxy")
	_, node := proxyLeaf(t, nodeCA, "node-a")
	noURI := *node
	noURI.URIs = nil
	noURIDER, err := x509.CreateCertificate(rand.Reader, &noURI, nodeCA.Cert, node.PublicKey, nodeCA.key)
	if err != nil {
		t.Fatal(err)
	}
	key, csr, err := NewNodeKey()
	_ = key
	if err != nil {
		t.Fatal(err)
	}
	expired, err := nodeCA.SignNodeCSR(csr, "expired-node", time.Now().Add(-2*time.Hour), time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	foreign, err := NewCA("foreign node root", time.Now())
	if err != nil {
		t.Fatal(err)
	}
	_, foreignNode := proxyLeaf(t, foreign, "node-a")
	called := false
	handler, err := TrustedProxyHandler(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { called = true; w.WriteHeader(200) }), nodeCA.Pool(), PayloadChecksum(allowed.Raw))
	if err != nil {
		t.Fatal(err)
	}
	for _, test := range []struct {
		name   string
		proxy  *x509.Certificate
		header []string
	}{
		{"wrong proxy", other, []string{escapedCertificate(node.Raw)}},
		{"missing certificate", allowed, nil}, {"malformed certificate", allowed, []string{"%ZZ"}},
		{"expired certificate", allowed, []string{escapedCertificate(expired.Raw)}},
		{"foreign CA", allowed, []string{escapedCertificate(foreignNode.Raw)}},
		{"no node URI", allowed, []string{escapedCertificate(noURIDER)}},
		{"two PEM blocks", allowed, []string{url.QueryEscape(string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: node.Raw})) + string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: node.Raw})))}},
		{"two headers", allowed, []string{escapedCertificate(node.Raw), escapedCertificate(node.Raw)}},
	} {
		t.Run(test.name, func(t *testing.T) {
			called = false
			req := httptest.NewRequest("POST", "https://gateway.test/v1/poll", nil)
			req.TLS = &tls.ConnectionState{VerifiedChains: [][]*x509.Certificate{{test.proxy, proxyCA.Cert}}}
			req.Header[proxyCertificateHeader] = test.header
			response := httptest.NewRecorder()
			handler.ServeHTTP(response, req)
			if called || response.Code < 400 {
				t.Fatal("proxy boundary accepted untrusted identity")
			}
		})
	}
}

func TestIdentityHeaderWithoutVerifiedUpstreamTLSIsRejected(t *testing.T) {
	ca, err := NewCA("test root", time.Now())
	if err != nil {
		t.Fatal(err)
	}
	_, leaf := proxyLeaf(t, ca, "proxy")
	called := false
	handler, err := TrustedProxyHandler(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { called = true }), ca.Pool(), PayloadChecksum(leaf.Raw))
	if err != nil {
		t.Fatal(err)
	}
	req := httptest.NewRequest("POST", "http://gateway.test/v1/enroll", nil)
	req.Header.Set(proxyCertificateHeader, escapedCertificate(leaf.Raw))
	req.TLS = nil
	response := httptest.NewRecorder()
	handler.ServeHTTP(response, req)
	if called || response.Code < 400 {
		t.Fatal("raw identity header bypassed upstream authentication")
	}
}
