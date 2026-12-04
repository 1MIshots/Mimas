package api

import (
	"encoding/json"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/auth"
)

func TestAccessLogKeepsRateSummaryAndOtherStatuses(t *testing.T) {
	var logs syncBuffer
	logger := slog.New(slog.NewJSONHandler(&logs, nil))
	integration, err := newAPI(nil, nil, nil, logger, Options{
		Class: ClassIntegration, IntegrationAddressPerMinute: 1, Listener: "listen",
	}, nil)
	if err != nil {
		t.Fatal(err)
	}
	h := &handlerForLogTest{integration: integration, logger: logger}
	serve := AccessLog(logger, http.HandlerFunc(h.serve))
	request := func(path string) *httptest.ResponseRecorder {
		t.Helper()
		w := httptest.NewRecorder()
		serve.ServeHTTP(w, httptest.NewRequest(http.MethodGet, path, nil))
		return w
	}
	initial := request("/missing")
	if initial.Code != http.StatusNotFound {
		t.Fatalf("initial response: %d %s", initial.Code, initial.Body)
	}
	for range 3 {
		w := request("/missing")
		var body map[string]any
		if err := json.Unmarshal(w.Body.Bytes(), &body); err != nil {
			t.Fatal(err)
		}
		id := w.Header().Get("X-Correlation-ID")
		if w.Code != http.StatusTooManyRequests || body["error"] != "rate_limited" ||
			id == "" || body["correlation_id"] != id || w.Header().Get("Retry-After") == "" {
			t.Fatalf("rate refusal: %d %v %v", w.Code, w.Header(), body)
		}
		if strings.Contains(logs.String(), id) {
			t.Errorf("rate refusal %s was logged individually", id)
		}
	}
	locked := request("/locked")
	if locked.Code != http.StatusTooManyRequests {
		t.Fatalf("lockout: %d %s", locked.Code, locked.Body)
	}
	out := logs.String()
	if strings.Count(out, "requests refused over the rate limit") != 1 ||
		strings.Count(out, "http request") != 2 ||
		!strings.Contains(out, initial.Header().Get("X-Correlation-ID")) ||
		!strings.Contains(out, locked.Header().Get("X-Correlation-ID")) {
		t.Fatalf("expected the summary and access lines for 404 and the account lockout:\n%s", out)
	}
}

type handlerForLogTest struct {
	integration http.Handler
	logger      *slog.Logger
}

func (h *handlerForLogTest) serve(w http.ResponseWriter, r *http.Request) {
	if r.URL.Path == "/locked" {
		api := &handler{logger: h.logger}
		api.secure(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			api.fail(w, "login", &auth.LockedError{RetryAfter: time.Second})
		})).ServeHTTP(w, r)
		return
	}
	h.integration.ServeHTTP(w, r)
}
