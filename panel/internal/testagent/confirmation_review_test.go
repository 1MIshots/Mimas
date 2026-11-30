package testagent

// Regression test from the Codex review of PR #27 (2026-11-30), moved here
// unchanged except for formatting.

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/access"
)

// Simulate one lost/rejected applied request, while the agent has already
// materialized and retained the valid version. A later Sync must retry it.
func TestReviewCurrentStateRetriesAnUnrecordedConfirmation(t *testing.T) {
	entry := access.NewEntry("00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002", 1, nil, nil)
	set := access.Set{entry.EntitlementID: entry}
	var calls atomic.Int32
	var accepted atomic.Bool
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/v1/access/pull":
			var in struct {
				Seq int64 `json:"seq"`
			}
			if err := json.NewDecoder(r.Body).Decode(&in); err != nil {
				w.WriteHeader(400)
				return
			}
			if in.Seq == 0 {
				json.NewEncoder(w).Encode(map[string]any{"mode": "snapshot", "seq": 1, "hash": set.Hash(), "entries": []access.Entry{entry}})
			} else {
				json.NewEncoder(w).Encode(map[string]any{"mode": "current", "seq": 1, "hash": set.Hash()})
			}
		case "/v1/access/applied":
			if calls.Add(1) == 1 {
				w.WriteHeader(503)
				json.NewEncoder(w).Encode(map[string]string{"status": "temporary_failure"})
				return
			}
			accepted.Store(true)
			json.NewEncoder(w).Encode(map[string]string{"status": "recorded"})
		default:
			w.WriteHeader(404)
		}
	}))
	defer srv.Close()
	a := &Agent{addr: strings.TrimPrefix(srv.URL, "https://"), client: srv.Client(), set: access.Set{}}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	firstErr := a.Sync(ctx)
	if err := a.Sync(ctx); err != nil {
		t.Fatal(err)
	}
	if !accepted.Load() {
		t.Fatalf("Sync returned without restoring the unrecorded confirmation: applied calls=%d, first error=%v", calls.Load(), firstErr)
	}
}
