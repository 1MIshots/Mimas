package httpapi

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

type fakePinger struct {
	err   error
	delay time.Duration
}

func (f fakePinger) Ping(ctx context.Context) error {
	select {
	case <-time.After(f.delay):
		return f.err
	case <-ctx.Done():
		return ctx.Err()
	}
}

func serve(t *testing.T, h http.Handler, method, path string) *httptest.ResponseRecorder {
	t.Helper()
	rec := httptest.NewRecorder()
	h.ServeHTTP(rec, httptest.NewRequest(method, path, nil))
	return rec
}

func status(t *testing.T, rec *httptest.ResponseRecorder) string {
	t.Helper()
	var body struct {
		Status string `json:"status"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("body %q: %v", rec.Body.String(), err)
	}
	return body.Status
}

func TestLivenessDoesNotDependOnTheDatabase(t *testing.T) {
	h := NewHealth(fakePinger{err: errors.New("down")}, time.Second)
	rec := serve(t, h, http.MethodGet, "/healthz")
	if rec.Code != http.StatusOK || status(t, rec) != "ok" {
		t.Fatalf("healthz = %d %s", rec.Code, rec.Body.String())
	}
	if rec.Header().Get("Content-Type") != "application/json" || rec.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("headers = %v", rec.Header())
	}
}

func TestReadinessFollowsTheDatabase(t *testing.T) {
	if rec := serve(t, NewHealth(fakePinger{}, time.Second), http.MethodGet, "/readyz"); rec.Code != http.StatusOK || status(t, rec) != "ok" {
		t.Fatalf("ready with database = %d %s", rec.Code, rec.Body.String())
	}
	rec := serve(t, NewHealth(fakePinger{err: errors.New("password authentication failed for user mimas")}, time.Second),
		http.MethodGet, "/readyz")
	if rec.Code != http.StatusServiceUnavailable || status(t, rec) != "unavailable" {
		t.Fatalf("ready without database = %d %s", rec.Code, rec.Body.String())
	}
	if strings.Contains(rec.Body.String(), "password") {
		t.Fatalf("readiness leaks the database error: %s", rec.Body.String())
	}
}

func TestReadinessCheckIsBoundedByItsTimeout(t *testing.T) {
	h := NewHealth(fakePinger{delay: time.Hour}, 50*time.Millisecond)
	done := make(chan *httptest.ResponseRecorder, 1)
	go func() { done <- serve(t, h, http.MethodGet, "/readyz") }()
	select {
	case rec := <-done:
		if rec.Code != http.StatusServiceUnavailable {
			t.Fatalf("slow database: %d", rec.Code)
		}
	case <-time.After(2 * time.Second):
		t.Fatal("readiness check is not bounded by its timeout")
	}
}

func TestOnlyGetAndHeadAndKnownPaths(t *testing.T) {
	h := NewHealth(fakePinger{}, time.Second)
	if rec := serve(t, h, http.MethodPost, "/healthz"); rec.Code != http.StatusMethodNotAllowed || rec.Header().Get("Allow") != "GET, HEAD" {
		t.Fatalf("POST = %d allow=%q", rec.Code, rec.Header().Get("Allow"))
	}
	if rec := serve(t, h, http.MethodHead, "/readyz"); rec.Code != http.StatusOK {
		t.Fatalf("HEAD = %d", rec.Code)
	}
	if rec := serve(t, h, http.MethodGet, "/other"); rec.Code != http.StatusNotFound {
		t.Fatalf("unknown path = %d", rec.Code)
	}
}
