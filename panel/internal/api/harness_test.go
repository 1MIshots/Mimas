package api

import (
	"context"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"testing"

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
// operation. It exists only in test code: the program has noConfirmation
// until A2 step 4 (ADR-0023, the owner's order of introduction).
type confirmedForTests struct{}

func (confirmedForTests) Confirmed(context.Context, auth.Principal) (bool, error) { return true, nil }

func mustAPI(t *testing.T, svc *auth.Service, pool *pgxpool.Pool, store *nodes.Store, logger *slog.Logger, confirm confirmer) http.Handler {
	t.Helper()
	h, err := newAPI(svc, pool, store, logger, Options{WebOrigins: []string{testOrigin}}, confirm)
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
