package control

import (
	"bufio"
	"bytes"
	"context"
	"crypto/tls"
	"errors"
	"io"
	"log/slog"
	"net"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/pki"
	"github.com/1mishots/mimas/panel/internal/server"
)

func TestControlTLSConfigUsesACertificateProviderEvenWithoutSNI(t *testing.T) {
	ca, err := pki.Generate(time.Now())
	if err != nil {
		t.Fatal(err)
	}
	cfg, err := TLSConfig(ca, []string{"127.0.0.1"})
	if err != nil {
		t.Fatal(err)
	}
	if cfg.GetCertificate == nil || len(cfg.Certificates) != 0 {
		t.Fatal("a static certificate bypasses renewal on a TLS handshake without SNI")
	}
	if _, err := cfg.GetCertificate(&tls.ClientHelloInfo{}); err != nil {
		t.Fatal(err)
	}
}

func TestControlTLSConfigRejectsInvalidSigningConfiguration(t *testing.T) {
	now := time.Date(2030, 1, 1, 0, 0, 0, 0, time.UTC)
	ca := certificateCA(t, now)
	if _, err := tlsConfig(ca, nil, func() time.Time { return now }); err == nil {
		t.Fatal("constructed TLS config without server names")
	}
	if _, err := tlsConfig(ca, []string{"panel.example"}, func() time.Time { return ca.Certificate().NotAfter }); err == nil {
		t.Fatal("constructed TLS config with an expired CA")
	}
}

type certificateClock struct{ nanos atomic.Int64 }

func (c *certificateClock) now() time.Time   { return time.Unix(0, c.nanos.Load()).UTC() }
func (c *certificateClock) set(at time.Time) { c.nanos.Store(at.UnixNano()) }

func certificateCA(t *testing.T, at time.Time) *pki.CA {
	t.Helper()
	ca, err := pki.Generate(at)
	if err != nil {
		t.Fatal(err)
	}
	return ca
}

func certificateGet(t *testing.T, c *serverCertificates) *tls.Certificate {
	t.Helper()
	cert, err := c.get(&tls.ClientHelloInfo{})
	if err != nil {
		t.Fatal(err)
	}
	return cert
}

func quietCertificateLogger() *slog.Logger { return slog.New(slog.NewTextHandler(io.Discard, nil)) }

func TestServerCertificateRenewsAtTheDeadlineOnce(t *testing.T) {
	var clock certificateClock
	clock.set(time.Date(2030, 1, 1, 0, 0, 0, 0, time.UTC))
	ca := certificateCA(t, clock.now())
	var calls atomic.Int32
	c, err := newServerCertificates(ca.Certificate(), clock.now, func(at time.Time) (tls.Certificate, error) {
		calls.Add(1)
		return ca.ServerCertificate([]string{"panel.example"}, at)
	}, quietCertificateLogger())
	if err != nil {
		t.Fatal(err)
	}
	old := certificateGet(t, c)
	oldDER := bytes.Clone(old.Certificate[0])
	deadline := old.Leaf.NotAfter.Add(-7 * 24 * time.Hour)
	clock.set(deadline.Add(-time.Nanosecond))
	if cert := certificateGet(t, c); cert != old || calls.Load() != 1 {
		t.Fatal("renewed before the seven-day deadline")
	}
	clock.set(deadline)
	const parallel = 32
	start := make(chan struct{})
	pairs, failures := make(chan *tls.Certificate, parallel), make(chan error, parallel)
	var wg sync.WaitGroup
	for range parallel {
		wg.Go(func() {
			<-start
			cert, err := c.get(&tls.ClientHelloInfo{})
			pairs <- cert
			failures <- err
		})
	}
	close(start)
	wg.Wait()
	for range parallel {
		cert, err := <-pairs, <-failures
		if err != nil || cert == nil {
			t.Fatalf("concurrent renewal: %v", err)
		}
		if cert == old || cert.Leaf.SerialNumber.Cmp(old.Leaf.SerialNumber) == 0 || !cert.Leaf.NotAfter.After(old.Leaf.NotAfter) {
			t.Fatal("did not issue a fresh certificate with a later expiry")
		}
		if cert != c.current {
			t.Fatal("concurrent handshakes did not share the renewed certificate")
		}
	}
	if calls.Load() != 2 || !bytes.Equal(old.Certificate[0], oldDER) {
		t.Fatalf("issuances=%d, old certificate modified=%v", calls.Load(), !bytes.Equal(old.Certificate[0], oldDER))
	}
	if bytes.Equal(old.Certificate[0], c.current.Certificate[0]) || old.PrivateKey == c.current.PrivateKey {
		t.Fatal("renewal reused the leaf or private key")
	}
	if !bytes.Equal(old.Certificate[1], c.current.Certificate[1]) {
		t.Fatal("renewal replaced the pinned CA")
	}
}

func TestServerCertificateRenewalRetriesWithoutDiscardingTheValidLeaf(t *testing.T) {
	var clock certificateClock
	clock.set(time.Date(2030, 1, 1, 0, 0, 0, 0, time.UTC))
	ca := certificateCA(t, clock.now())
	var calls int
	fail := false
	var logs bytes.Buffer
	c, err := newServerCertificates(ca.Certificate(), clock.now, func(at time.Time) (tls.Certificate, error) {
		calls++
		if fail {
			return tls.Certificate{}, errors.New("test-secret-marker-do-not-log")
		}
		return ca.ServerCertificate([]string{"panel.example"}, at)
	}, slog.New(slog.NewJSONHandler(&logs, nil)))
	if err != nil {
		t.Fatal(err)
	}
	old := certificateGet(t, c)
	clock.set(c.renewAt)
	fail = true
	if cert := certificateGet(t, c); cert != old || calls != 2 {
		t.Fatal("a transient issue failure discarded a valid certificate")
	}
	clock.set(clock.now().Add(59 * time.Second))
	for range 10 {
		if certificateGet(t, c) != old {
			t.Fatal("retry delay changed the certificate")
		}
	}
	if calls != 2 {
		t.Fatal("retried on every handshake during the retry delay")
	}
	fail = false
	clock.set(clock.now().Add(time.Second))
	if cert := certificateGet(t, c); cert == old || calls != 3 {
		t.Fatal("did not recover at the one-minute retry boundary")
	}
	if strings.Contains(logs.String(), "test-secret-marker") || !strings.Contains(logs.String(), "renewal failed") || !strings.Contains(logs.String(), "certificate renewed") {
		t.Fatalf("missing lifecycle log or secret leaked: %s", logs.String())
	}
}

func TestServerCertificateNeverFallsBackAfterExpiryOrClockRollback(t *testing.T) {
	for _, state := range []string{"expired", "clock rollback"} {
		t.Run(state, func(t *testing.T) {
			var clock certificateClock
			clock.set(time.Date(2030, 1, 1, 0, 0, 0, 0, time.UTC))
			ca := certificateCA(t, clock.now().Add(-365*24*time.Hour))
			fail := false
			calls := 0
			c, err := newServerCertificates(ca.Certificate(), clock.now, func(at time.Time) (tls.Certificate, error) {
				calls++
				if fail {
					return tls.Certificate{}, errors.New("issuer unavailable")
				}
				return ca.ServerCertificate([]string{"panel.example"}, at)
			}, quietCertificateLogger())
			if err != nil {
				t.Fatal(err)
			}
			old := certificateGet(t, c)
			fail = true
			clock.set(old.Leaf.NotAfter.Add(-time.Second))
			certificateGet(t, c) // failed renewal, retryAt is after expiry
			if state == "expired" {
				clock.set(old.Leaf.NotAfter)
			} else {
				clock.set(old.Leaf.NotBefore.Add(-time.Second))
			}
			if cert, err := c.get(nil); err == nil || cert != nil || calls != 3 {
				t.Fatalf("unusable leaf returned or retry suppressed: cert=%v err=%v calls=%d", cert != nil, err, calls)
			}
			fail = false
			if cert := certificateGet(t, c); cert == old {
				t.Fatal("did not recover without restarting the process")
			}
		})
	}
}

func TestServerCertificateProviderStopsAtCAExpiry(t *testing.T) {
	var clock certificateClock
	clock.set(time.Date(2030, 1, 1, 0, 0, 0, 0, time.UTC))
	ca := certificateCA(t, clock.now().Add(-10*365*24*time.Hour+36*time.Hour))
	calls := 0
	c, err := newServerCertificates(ca.Certificate(), clock.now, func(at time.Time) (tls.Certificate, error) {
		calls++
		return ca.ServerCertificate([]string{"panel.example"}, at)
	}, quietCertificateLogger())
	if err != nil {
		t.Fatal(err)
	}
	old := certificateGet(t, c)
	clock.set(ca.Certificate().NotAfter.Add(-time.Second))
	if certificateGet(t, c) != old || calls != 1 {
		t.Fatal("keeps reissuing a certificate that cannot outlive its CA")
	}
	clock.set(ca.Certificate().NotAfter)
	if cert, err := c.get(nil); err == nil || cert != nil || calls != 1 {
		t.Fatal("expired CA reused or needlessly asked to sign")
	}
	clock.set(ca.Certificate().NotBefore.Add(-time.Second))
	if cert, err := c.get(nil); err == nil || cert != nil || calls != 1 {
		t.Fatal("not-yet-valid CA reused or asked to sign")
	}
}

func TestServerCertificateCannotExpireDuringFailedRenewalAndBecomeFallback(t *testing.T) {
	var clock certificateClock
	clock.set(time.Date(2030, 1, 1, 0, 0, 0, 0, time.UTC))
	ca := certificateCA(t, clock.now())
	fail := false
	var expires time.Time
	c, err := newServerCertificates(ca.Certificate(), clock.now, func(at time.Time) (tls.Certificate, error) {
		if fail {
			clock.set(expires) // a slow or suspended issuer crossed the deadline
			return tls.Certificate{}, errors.New("issuer unavailable")
		}
		return ca.ServerCertificate([]string{"panel.example"}, at)
	}, quietCertificateLogger())
	if err != nil {
		t.Fatal(err)
	}
	expires = c.current.Leaf.NotAfter
	clock.set(c.renewAt)
	fail = true
	if cert, err := c.get(nil); err == nil || cert != nil {
		t.Fatal("leaf expired during failed renewal but was returned as a valid fallback")
	}
}

func TestServerCertificateProviderRejectsInitialIssuanceFailures(t *testing.T) {
	now := time.Date(2030, 1, 1, 0, 0, 0, 0, time.UTC)
	ca := certificateCA(t, now)
	for name, issue := range map[string]func(time.Time) (tls.Certificate, error){
		"signing error": func(time.Time) (tls.Certificate, error) { return tls.Certificate{}, errors.New("issuer unavailable") },
		"no leaf":       func(time.Time) (tls.Certificate, error) { return tls.Certificate{}, nil },
		"invalid leaf": func(time.Time) (tls.Certificate, error) {
			return tls.Certificate{Certificate: [][]byte{[]byte("not DER")}}, nil
		},
	} {
		t.Run(name, func(t *testing.T) {
			if c, err := newServerCertificates(ca.Certificate(), func() time.Time { return now }, issue, quietCertificateLogger()); err == nil || c != nil {
				t.Fatal("constructed a provider without a usable initial certificate")
			}
		})
	}
}

func TestRenewalKeepsOnlyTheConfiguredServerNames(t *testing.T) {
	var clock certificateClock
	clock.set(time.Date(2030, 1, 1, 0, 0, 0, 0, time.UTC))
	ca := certificateCA(t, clock.now())
	names := []string{"panel.example", "127.0.0.1"}
	cfg, err := tlsConfig(ca, names, clock.now)
	if err != nil {
		t.Fatal(err)
	}
	names[0] = "changed.example"
	clock.set(clock.now().Add(31 * 24 * time.Hour))
	cert, err := cfg.GetCertificate(&tls.ClientHelloInfo{ServerName: "client-supplied.example"})
	if err != nil {
		t.Fatal(err)
	}
	for _, name := range []string{"panel.example", "127.0.0.1"} {
		if err := cert.Leaf.VerifyHostname(name); err != nil {
			t.Fatal(err)
		}
	}
	for _, name := range []string{"changed.example", "client-supplied.example"} {
		if cert.Leaf.VerifyHostname(name) == nil {
			t.Fatalf("issued a certificate for unconfigured name %s", name)
		}
	}
}

// Move only the injected clock, not the machine clock. Exercise the same
// TLSConfig -> tls.NewListener -> server.Run path as serve, using actual
// mutual TLS and HTTP/2. An existing streaming response must survive while
// a new connection, after the old leaf's expiry, verifies a fresh leaf.
func TestControlCertificateRenewalKeepsHTTP2StreamAndAcceptsNewMTLS(t *testing.T) {
	var clock certificateClock
	clock.set(time.Now().Truncate(time.Second))
	ca := certificateCA(t, clock.now())
	cfg, err := tlsConfig(ca, []string{"127.0.0.1"}, clock.now)
	if err != nil {
		t.Fatal(err)
	}
	cfg.Time = clock.now
	key, csr := nodeKey(t)
	node, err := ca.SignNodeCSR(csr, "3f2b8c1e-5d4a-4b6f-9a0e-1c2d3e4f5a6b", clock.now(), 90*24*time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	identity := tls.Certificate{Certificate: [][]byte{node.Raw}, PrivateKey: key}
	release := make(chan struct{})
	var releaseOnce sync.Once
	finishStream := func() { releaseOnce.Do(func() { close(release) }) }
	defer finishStream()
	srv := server.New(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.TLS == nil || len(r.TLS.VerifiedChains) == 0 {
			http.Error(w, "node certificate required", http.StatusUnauthorized)
			return
		}
		if r.URL.Path != "/stream" {
			_, _ = io.WriteString(w, "ok")
			return
		}
		_, _ = io.WriteString(w, "before\n")
		if err := http.NewResponseController(w).Flush(); err != nil {
			return
		}
		select {
		case <-release:
			_, _ = io.WriteString(w, "after\n")
		case <-r.Context().Done():
		}
	}))
	plain, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	listener := tls.NewListener(plain, cfg)
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan error, 1)
	go func() { done <- server.Run(ctx, listener, srv, 5*time.Second) }()
	defer func() {
		finishStream()
		cancel()
		if err := <-done; err != nil {
			t.Error(err)
		}
	}()
	client := func() *http.Client {
		tr := &http.Transport{ForceAttemptHTTP2: true, TLSClientConfig: &tls.Config{
			RootCAs: ca.Pool(), Certificates: []tls.Certificate{identity}, Time: clock.now, MinVersion: tls.VersionTLS13,
		}}
		t.Cleanup(tr.CloseIdleConnections)
		return &http.Client{Transport: tr, Timeout: 10 * time.Second}
	}
	address := "https://" + listener.Addr().String()
	stream, err := client().Get(address + "/stream")
	if err != nil {
		t.Fatal(err)
	}
	defer stream.Body.Close()
	reader := bufio.NewReader(stream.Body)
	if line, err := reader.ReadString('\n'); err != nil || line != "before\n" || stream.ProtoMajor != 2 {
		t.Fatalf("initial HTTP/2 stream: %q %v (%s)", line, err, stream.Proto)
	}
	old := stream.TLS.PeerCertificates[0]
	clock.set(clock.now().Add(31 * 24 * time.Hour))
	response, err := client().Get(address + "/")
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	_, _ = io.Copy(io.Discard, response.Body)
	if response.StatusCode != 200 || response.ProtoMajor != 2 || response.TLS.PeerCertificates[0].SerialNumber.Cmp(old.SerialNumber) == 0 {
		t.Fatalf("new mTLS connection did not receive a renewed certificate over HTTP/2: %s, status %d", response.Proto, response.StatusCode)
	}
	finishStream()
	if line, err := reader.ReadString('\n'); err != nil || line != "after\n" {
		t.Fatalf("certificate renewal interrupted the old stream: %q %v", line, err)
	}
}
