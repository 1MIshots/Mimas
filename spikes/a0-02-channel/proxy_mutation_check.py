"""Run proxy trust-boundary mutations; real nginx is mandatory for this suite."""
import os
import mutation_check as channel

if not os.environ.get("MIMAS_NGINX_BIN"):
    raise SystemExit("MIMAS_NGINX_BIN is required; proxy mutations cannot be skipped")
os.environ["MIMAS_NGINX_REQUIRED"] = "1"
channel.CASES = [
    ("exact upstream proxy identity", "proxy.go", "./spikes/a0-02-channel",
     "if fingerprint(r.TLS.VerifiedChains[0][0].Raw) != proxyCertificatePin {", "if false {",
     "TestProxyBoundaryRejectsAnotherProxyAndBadNodeCertificate"),
    ("node CA and validity verified after proxy", "proxy.go", "./spikes/a0-02-channel",
     "chains, err := leaf.Verify(x509.VerifyOptions{Roots: nodeRoots, CurrentTime: time.Now(), KeyUsages: []x509.ExtKeyUsage{x509.ExtKeyUsageClientAuth}})",
     "chains, err := [][]*x509.Certificate{{leaf}}, error(nil); _ = time.Now()",
     "TestProxyBoundaryRejectsAnotherProxyAndBadNodeCertificate"),
    ("single forwarded certificate header", "proxy.go", "./spikes/a0-02-channel",
     "if len(values) != 1 || len(values[0]) == 0 || len(values[0]) > 16<<10 {",
     "if len(values) == 0 {", "TestProxyBoundaryRejectsAnotherProxyAndBadNodeCertificate"),
    ("no extra PEM certificates", "proxy.go", "./spikes/a0-02-channel",
     "len(bytes.TrimSpace(rest)) != 0", "len(bytes.TrimSpace(rest)) < 0",
     "TestProxyBoundaryRejectsAnotherProxyAndBadNodeCertificate"),
    ("certificate contains node identity", "proxy.go", "./spikes/a0-02-channel",
     "if _, err := NodeIDFromCert(leaf); err != nil {",
     "if _, err := NodeIDFromCert(leaf); false && err != nil {",
     "TestProxyBoundaryRejectsAnotherProxyAndBadNodeCertificate"),
    ("unverified upstream refused safely", "proxy.go", "./spikes/a0-02-channel",
     "if r.TLS == nil || len(r.TLS.VerifiedChains) == 0 || len(r.TLS.VerifiedChains[0]) == 0 || r.TLS.VerifiedChains[0][0] == nil {",
     "if false {", "TestIdentityHeaderWithoutVerifiedUpstreamTLSIsRejected"),
    ("nginx verifies upstream server name", "nginx_test.go", "./spikes/a0-02-channel",
     "proxy_ssl_verify on;", "proxy_ssl_verify off;",
     "TestNginxMTLSProxyCannotSelectAnotherNodeByHeader"),
    ("nginx replaces externally injected identity", "nginx_test.go", "./spikes/a0-02-channel",
     "proxy_set_header X-Mimas-Node-Cert $ssl_client_escaped_cert;",
     'set $mimas_node_cert $ssl_client_escaped_cert;\n'
     'if ($http_x_mimas_node_cert != "") { set $mimas_node_cert $http_x_mimas_node_cert; }\n'
     'proxy_set_header X-Mimas-Node-Cert $mimas_node_cert;',
     "TestNginxMTLSProxyCannotSelectAnotherNodeByHeader"),
]

channel.main()
