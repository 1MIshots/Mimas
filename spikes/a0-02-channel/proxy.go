package channel

import (
	"bytes"
	"crypto/x509"
	"encoding/pem"
	"errors"
	"net/http"
	"net/url"
	"strings"
	"time"
)

const ProxyCertificateHeader = "X-Mimas-Node-Cert"

// TrustedProxyHandler is the optional A0 TLS-termination boundary. The caller
// must require a verified proxy client certificate on the private upstream.
func TrustedProxyHandler(next http.Handler, nodeRoots *x509.CertPool, proxyCertificatePin string) (http.Handler, error) {
	if next == nil || nodeRoots == nil || !validDigest(proxyCertificatePin) {
		return nil, errors.New("proxy handler needs node roots and exact proxy certificate pin")
	}
	proxyCertificatePin = strings.ToLower(proxyCertificatePin)
	nodeRoots = nodeRoots.Clone()
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.TLS == nil || len(r.TLS.VerifiedChains) == 0 || len(r.TLS.VerifiedChains[0]) == 0 || r.TLS.VerifiedChains[0][0] == nil {
			http.Error(w, "verified upstream TLS required", http.StatusUnauthorized)
			return
		}
		if fingerprint(r.TLS.VerifiedChains[0][0].Raw) != proxyCertificatePin {
			http.Error(w, "proxy identity refused", http.StatusForbidden)
			return
		}
		forwarded := r.Clone(r.Context())
		connectionState := *r.TLS
		connectionState.PeerCertificates = nil
		connectionState.VerifiedChains = nil
		if r.URL.Path != "/v1/enroll" {
			values := r.Header.Values(ProxyCertificateHeader)
			if len(values) != 1 || len(values[0]) == 0 || len(values[0]) > 16<<10 {
				http.Error(w, "single node certificate required", http.StatusUnauthorized)
				return
			}
			decoded, err := url.QueryUnescape(values[0])
			if err != nil {
				http.Error(w, "invalid node certificate encoding", http.StatusBadRequest)
				return
			}
			block, rest := pem.Decode([]byte(decoded))
			if block == nil || block.Type != "CERTIFICATE" || len(bytes.TrimSpace(rest)) != 0 {
				http.Error(w, "invalid node certificate", http.StatusBadRequest)
				return
			}
			leaf, err := x509.ParseCertificate(block.Bytes)
			if err != nil {
				http.Error(w, "invalid node certificate", http.StatusBadRequest)
				return
			}
			chains, err := leaf.Verify(x509.VerifyOptions{Roots: nodeRoots, CurrentTime: time.Now(), KeyUsages: []x509.ExtKeyUsage{x509.ExtKeyUsageClientAuth}})
			if err != nil {
				http.Error(w, "node certificate verification refused", http.StatusUnauthorized)
				return
			}
			if _, err := NodeIDFromCert(leaf); err != nil {
				http.Error(w, "node certificate identity refused", http.StatusUnauthorized)
				return
			}
			connectionState.PeerCertificates = []*x509.Certificate{leaf}
			connectionState.VerifiedChains = chains
		}
		forwarded.TLS = &connectionState
		for _, header := range []string{ProxyCertificateHeader, "X-Node-ID", "X-Forwarded-Client-Cert"} {
			forwarded.Header.Del(header)
		}
		next.ServeHTTP(w, forwarded)
	}), nil
}
