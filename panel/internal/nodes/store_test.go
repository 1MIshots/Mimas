package nodes

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"errors"
	"net/url"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgconn"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/db"
	"github.com/1mishots/mimas/panel/internal/dbtest"
	"github.com/1mishots/mimas/panel/internal/pki"
	"github.com/1mishots/mimas/panel/internal/schema"
)

// MIM-NODE-001, ADR-0019: one-time enrollment, one current certificate,
// identity checked against the database on every use.

func testCtx(t *testing.T) context.Context {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	t.Cleanup(cancel)
	return ctx
}

func fixture(t *testing.T) (*Store, *pgxpool.Pool) {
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
	return New(pool, ca), pool
}

func newCSR(t *testing.T) []byte {
	t.Helper()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	der, err := x509.CreateCertificateRequest(rand.Reader, &x509.CertificateRequest{Subject: pkix.Name{CommonName: "node"}}, key)
	if err != nil {
		t.Fatal(err)
	}
	return der
}

func node(t *testing.T, s *Store, name string) Node {
	t.Helper()
	n, err := s.CreateNode(testCtx(t), name)
	if err != nil {
		t.Fatal(err)
	}
	return n
}

func token(t *testing.T, s *Store, nodeID string) string {
	t.Helper()
	tok, _, err := s.IssueEnrollmentToken(testCtx(t), nodeID, time.Hour)
	if err != nil {
		t.Fatal(err)
	}
	return tok
}

func enroll(t *testing.T, s *Store, nodeID string) *x509.Certificate {
	t.Helper()
	cert, err := s.Enroll(testCtx(t), token(t, s, nodeID), newCSR(t))
	if err != nil {
		t.Fatal(err)
	}
	return cert
}

func count(t *testing.T, pool *pgxpool.Pool, query string, args ...any) int {
	t.Helper()
	var n int
	if err := pool.QueryRow(testCtx(t), query, args...).Scan(&n); err != nil {
		t.Fatal(err)
	}
	return n
}

func TestEnrollmentTokenIsSingleUseAndBoundToItsNode(t *testing.T) {
	s, _ := fixture(t)
	n := node(t, s, "eu-1")
	tok := token(t, s, n.ID)
	if !strings.HasPrefix(tok, tokenPrefix) {
		t.Fatalf("token shape %q", tok)
	}
	cert, err := s.Enroll(testCtx(t), tok, newCSR(t))
	if err != nil {
		t.Fatal(err)
	}
	if id, err := pki.NodeIDFromCert(cert); err != nil || id != n.ID {
		t.Fatalf("certificate identity %q %v, want %s", id, err, n.ID)
	}
	if _, err := s.Enroll(testCtx(t), tok, newCSR(t)); !errors.Is(err, ErrInvalidToken) {
		t.Fatalf("token reused: %v", err)
	}
}

func TestEnrollmentTokenExpiresAndHasABoundedLifetime(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, "eu-1")
	for _, ttl := range []time.Duration{0, -time.Minute, 25 * time.Hour} {
		if _, _, err := s.IssueEnrollmentToken(testCtx(t), n.ID, ttl); !errors.Is(err, ErrInvalid) {
			t.Fatalf("ttl %v: %v", ttl, err)
		}
	}
	if _, _, err := s.IssueEnrollmentToken(testCtx(t), "00000000-0000-0000-0000-000000000000", time.Hour); !errors.Is(err, ErrNotFound) {
		t.Fatalf("token for an unknown node: %v", err)
	}
	tok := token(t, s, n.ID)
	if _, err := pool.Exec(testCtx(t), `UPDATE mimas.node_enrollment_tokens SET created_at = now() - interval '2 hours', expires_at = now() - interval '1 second'`); err != nil {
		t.Fatal(err)
	}
	for _, bad := range []string{tok, "", "mimas_enroll_x", tokenPrefix + strings.Repeat("A", 43), strings.Replace(tok, tokenPrefix, "mimas_api_", 1)} {
		if _, err := s.Enroll(testCtx(t), bad, newCSR(t)); !errors.Is(err, ErrInvalidToken) {
			t.Fatalf("token %q: %v", bad, err)
		}
	}
	if count(t, pool, `SELECT count(*) FROM mimas.node_certificates`) != 0 {
		t.Fatal("a certificate was recorded for an invalid token")
	}
}

// The pre-check and the transaction are separated by signing the CSR; a
// token that expires in between must not enroll (as for setup, ADR-0017).
func TestTokenExpiringWhileTheCSRIsSignedIsRefused(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, "eu-1")
	tok := token(t, s, n.ID)
	s.afterSign = func() {
		if _, err := pool.Exec(context.Background(), `UPDATE mimas.node_enrollment_tokens SET created_at = now() - interval '2 hours', expires_at = now() - interval '1 second'`); err != nil {
			t.Error(err)
		}
	}
	if _, err := s.Enroll(testCtx(t), tok, newCSR(t)); !errors.Is(err, ErrInvalidToken) {
		t.Fatalf("token expired during signing: %v", err)
	}
	if count(t, pool, `SELECT count(*) FROM mimas.node_certificates`) != 0 {
		t.Fatal("certificate recorded with an expired token")
	}
}

func TestBadCSRDoesNotSpendTheToken(t *testing.T) {
	s, _ := fixture(t)
	n := node(t, s, "eu-1")
	tok := token(t, s, n.ID)
	if _, err := s.Enroll(testCtx(t), tok, []byte("not a csr")); !errors.Is(err, ErrInvalidCSR) {
		t.Fatalf("bad CSR: %v", err)
	}
	if _, err := s.Enroll(testCtx(t), tok, newCSR(t)); err != nil {
		t.Fatalf("token spent by a bad CSR: %v", err)
	}
}

func TestParallelEnrollmentWithOneTokenIssuesOneCertificate(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, "eu-1")
	tok := token(t, s, n.ID)
	var wg sync.WaitGroup
	var ok atomic.Int32
	start := make(chan struct{})
	for range 16 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			csr := newCSR(t)
			<-start
			if _, err := s.Enroll(context.Background(), tok, csr); err == nil {
				ok.Add(1)
			} else if !errors.Is(err, ErrInvalidToken) {
				t.Errorf("enroll: %v", err)
			}
		}()
	}
	close(start)
	wg.Wait()
	if ok.Load() != 1 || count(t, pool, `SELECT count(*) FROM mimas.node_certificates`) != 1 {
		t.Fatalf("%d enrollments succeeded with one token", ok.Load())
	}
}

func TestReEnrollmentRevokesThePreviousCertificate(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, "eu-1")
	old := enroll(t, s, n.ID)
	fresh := enroll(t, s, n.ID)
	if _, err := s.Authorize(testCtx(t), old); !errors.Is(err, ErrUnauthorized) {
		t.Fatalf("certificate of the replaced VPS still works: %v", err)
	}
	if id, err := s.Authorize(testCtx(t), fresh); err != nil || id != n.ID {
		t.Fatalf("new certificate: %q %v", id, err)
	}
	if count(t, pool, `SELECT count(*) FROM mimas.node_certificates WHERE revoked_at IS NULL`) != 1 {
		t.Fatal("more than one current certificate")
	}
}

func TestAuthorizeChecksRevocationExpiryAndTheNodeOnEveryCall(t *testing.T) {
	s, pool := fixture(t)
	a, b := node(t, s, "eu-1"), node(t, s, "eu-2")
	certA := enroll(t, s, a.ID)
	enroll(t, s, b.ID)
	if id, err := s.Authorize(testCtx(t), certA); err != nil || id != a.ID {
		t.Fatalf("authorize: %q %v", id, err)
	}
	// A certificate with B's identity but A's serial is not B's certificate.
	forged := *certA
	forged.URIs = []*url.URL{mustURL(t, pki.NodeURIPrefix+b.ID)}
	if _, err := s.Authorize(testCtx(t), &forged); !errors.Is(err, ErrUnauthorized) {
		t.Fatalf("serial of one node accepted for another: %v", err)
	}
	if _, err := pool.Exec(testCtx(t), `UPDATE mimas.node_certificates SET issued_at = now() - interval '2 days', not_after = now() - interval '1 second' WHERE node_id = $1`, a.ID); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Authorize(testCtx(t), certA); !errors.Is(err, ErrUnauthorized) {
		t.Fatalf("expired certificate: %v", err)
	}
	certA = enroll(t, s, a.ID)
	if err := s.RevokeCertificate(testCtx(t), a.ID); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Authorize(testCtx(t), certA); !errors.Is(err, ErrUnauthorized) {
		t.Fatalf("revoked certificate: %v", err)
	}
	if err := s.RevokeCertificate(testCtx(t), "00000000-0000-0000-0000-000000000000"); !errors.Is(err, ErrNotFound) {
		t.Fatalf("revoke for an unknown node: %v", err)
	}
}

func TestNodeNamesAreValidatedAndUnique(t *testing.T) {
	s, _ := fixture(t)
	node(t, s, "ru-msk-1")
	if _, err := s.CreateNode(testCtx(t), "ru-msk-1"); !errors.Is(err, ErrExists) {
		t.Fatalf("duplicate name: %v", err)
	}
	for _, name := range []string{"", "RU", "-a", "a_b", strings.Repeat("a", 64)} {
		if _, err := s.CreateNode(testCtx(t), name); !errors.Is(err, ErrInvalid) {
			t.Fatalf("name %q: %v", name, err)
		}
	}
}

func TestHeartbeatMarksTheNodeOnlineForThirtySeconds(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, "eu-1")
	list, _ := s.List(testCtx(t), "", 1000)
	if len(list) != 1 || list[0].Online || list[0].LastSeenAt != nil {
		t.Fatalf("new node: %+v", list)
	}
	if err := s.Heartbeat(testCtx(t), n.ID, "0.1.0", 1); err != nil {
		t.Fatal(err)
	}
	list, _ = s.List(testCtx(t), "", 1000)
	if !list[0].Online || list[0].AgentVersion != "0.1.0" || list[0].ProtocolVersion != 1 {
		t.Fatalf("after heartbeat: %+v", list[0])
	}
	if _, err := pool.Exec(testCtx(t), `UPDATE mimas.nodes SET last_seen_at = now() - interval '31 seconds'`); err != nil {
		t.Fatal(err)
	}
	if list, _ = s.List(testCtx(t), "", 1000); list[0].Online {
		t.Fatal("node online 31 s after its last heartbeat")
	}
	if err := s.Heartbeat(testCtx(t), n.ID, strings.Repeat("v", 65), 1); !errors.Is(err, ErrInvalid) {
		t.Fatalf("oversized agent version: %v", err)
	}
}

func TestDatabaseAllowsOneCurrentCertificatePerNode(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, "eu-1")
	enroll(t, s, n.ID)
	_, err := pool.Exec(testCtx(t), `INSERT INTO mimas.node_certificates (node_id, serial, cert_sha256, enrollment_token_id, not_after)
		SELECT node_id, 'abc', decode(repeat('00', 32), 'hex'), enrollment_token_id, now() + interval '1 day' FROM mimas.node_certificates`)
	var pg *pgconn.PgError
	if !errors.As(err, &pg) || pg.Code != "23505" {
		t.Fatalf("second current certificate: %v", err)
	}
}

func TestDatabaseHoldsNoEnrollmentToken(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, "eu-1")
	tok := token(t, s, n.ID)
	var dump string
	if err := pool.QueryRow(testCtx(t), `SELECT string_agg(row_to_json(t)::text, ' ') FROM mimas.node_enrollment_tokens t`).Scan(&dump); err != nil {
		t.Fatal(err)
	}
	if strings.Contains(dump, tok) || strings.Contains(dump, tok[len(tokenPrefix):]) || dump == "" {
		t.Fatalf("token table: %s", dump)
	}
}

func mustURL(t *testing.T, s string) *url.URL {
	t.Helper()
	u, err := url.Parse(s)
	if err != nil {
		t.Fatal(err)
	}
	return u
}
