package api

import (
	"context"
	"crypto/ed25519"
	"crypto/hmac"
	"crypto/sha1"
	"encoding/base32"
	"encoding/binary"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/1mishots/mimas/panel/internal/auth"
	"github.com/1mishots/mimas/panel/internal/nodes"
)

// The admin UI address of the tests (ADR-0023 п.13): requests that claim to
// come to it set Host and Origin by hand.
const (
	testHost   = "admin.mimas.test:8443"
	testOrigin = "https://" + testHost
)

// confirmedForTests stands in for a TOTP confirmation of a dangerous
// operation, for tests of other things. It exists only in test code; the
// program's confirmer is the auth service (newEnvWith(t, nil)).
type confirmedForTests struct{}

func (confirmedForTests) Confirmed(context.Context, auth.Principal) (bool, error) { return true, nil }

// mustAPI builds the handler; with confirm nil exactly as the program does
// (New, whose confirmer is the auth service).
func mustAPI(t *testing.T, svc *auth.Service, pool *pgxpool.Pool, store *nodes.Store, logger *slog.Logger, confirm confirmer) http.Handler {
	t.Helper()
	opts := Options{WebOrigins: []string{testOrigin}, RecoveryKey: testRecoveryKey.Public().(ed25519.PublicKey)}
	var h http.Handler
	var err error
	if confirm == nil {
		h, err = New(svc, pool, store, logger, opts)
	} else {
		h, err = newAPI(svc, pool, store, logger, opts, confirm)
	}
	if err != nil {
		t.Fatal(err)
	}
	return h
}

// httptestServer serves h for the rest of the test and returns its URL.
func httptestServer(t *testing.T, h http.Handler) string {
	t.Helper()
	srv := httptest.NewServer(h)
	t.Cleanup(srv.Close)
	return srv.URL
}

// testClock is the TOTP clock of an API test. Every code a test makes moves
// it one step on, so one account can use several codes in a row without
// waiting for the real next step (each code is accepted once, ADR-0023 п.7).
// Session times keep the database clock.
type testClock struct {
	mu     sync.Mutex
	offset time.Duration
}

func (c *testClock) now(context.Context) (time.Time, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	return time.Now().Add(c.offset), nil
}

func (c *testClock) next() time.Time {
	c.mu.Lock()
	defer c.mu.Unlock()
	c.offset += 30 * time.Second
	return time.Now().Add(c.offset)
}

// totpAt computes an RFC 6238 code from the key the enrollment showed,
// independently of the program's implementation.
func totpAt(key string, at time.Time) string {
	seed, err := base32.StdEncoding.WithPadding(base32.NoPadding).DecodeString(key)
	if err != nil {
		panic(err)
	}
	var counter [8]byte
	binary.BigEndian.PutUint64(counter[:], uint64(at.Unix()/30))
	mac := hmac.New(sha1.New, seed)
	mac.Write(counter[:])
	sum := mac.Sum(nil)
	o := sum[19] & 0x0f
	return fmt.Sprintf("%06d", (binary.BigEndian.Uint32(sum[o:o+4])&0x7fffffff)%1000000)
}

// code is a fresh code of username: the clock moves one step first.
func (e *env) code(username string) string {
	e.t.Helper()
	key, ok := e.keys.Load(username)
	if !ok {
		e.t.Fatalf("%s has no TOTP key in this test", username)
	}
	return totpAt(key.(string), e.clock.next())
}

// sessionFor logs username in with its password and TOTP and returns a full
// Bearer session; an account without TOTP enables it on the way, as every
// account must (ADR-0023 В3-а).
func (e *env) sessionFor(username string) string {
	e.t.Helper()
	r := e.expect(e.do("POST", "/api/v1/sessions", "", map[string]string{"username": username, "password": password}), 201, "login "+username)
	token := r.body["token"].(string)
	switch r.body["stage"] {
	case "second_factor":
		r = e.expect(e.do("POST", "/api/v1/sessions/current/second-factor", token, map[string]string{"code": e.code(username)}), 201, "second factor")
	case "enrollment":
		r = e.enroll(username, token, nil)
	default:
		e.t.Fatalf("login stage: %s", r.raw)
	}
	if r.body["stage"] != "full" {
		e.t.Fatalf("not a full session: %s", r.raw)
	}
	return r.body["token"].(string)
}

// enroll enables TOTP in a restricted session (Bearer, or the browser's
// headers when headers is not nil) and returns the reply of the
// confirmation: the recovery codes and the new full session.
func (e *env) enroll(username, bearer string, headers map[string]string) response {
	e.t.Helper()
	send := func(path string, body any) response {
		if headers != nil {
			return e.request("POST", path, body, headers)
		}
		return e.do("POST", path, bearer, body)
	}
	r := e.expect(send("/api/v1/me/totp/enrollment", nil), 201, "start enrollment")
	key := r.body["secret"].(string)
	if !strings.Contains(r.body["otpauth_uri"].(string), "secret="+key) {
		e.t.Fatalf("enrollment: %s", r.raw)
	}
	e.keys.Store(username, key)
	return e.expect(send("/api/v1/me/totp/enrollment/confirm", map[string]string{"code": e.code(username)}), 201, "enable TOTP")
}

// confirm confirms dangerous operations for a full Bearer session.
func (e *env) confirm(session, username string) {
	e.t.Helper()
	e.expect(e.do("POST", "/api/v1/sessions/current/confirmation", session, map[string]string{"code": e.code(username)}), 200, "confirm")
}
