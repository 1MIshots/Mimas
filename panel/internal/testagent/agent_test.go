package testagent

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/access"
)

// A confirmation the panel did not take for a temporary reason is an error
// of Sync, not a quiet success; a hash_mismatch (409) is not an error: the
// next pull brings a snapshot.
func TestATemporaryRefusalIsVisibleAndAConflictIsNot(t *testing.T) {
	entry := access.NewEntry("00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002", 1, nil, nil)
	set := access.Set{entry.EntitlementID: entry}
	answer := http.StatusServiceUnavailable
	srv := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/v1/access/pull":
			var in struct {
				Seq int64 `json:"seq"`
			}
			_ = json.NewDecoder(r.Body).Decode(&in)
			if in.Seq == 0 {
				_ = json.NewEncoder(w).Encode(map[string]any{"mode": "snapshot", "seq": 1, "hash": set.Hash(), "entries": []access.Entry{entry}})
			} else {
				_ = json.NewEncoder(w).Encode(map[string]any{"mode": "current", "seq": 1, "hash": set.Hash()})
			}
		case "/v1/access/applied":
			w.WriteHeader(answer)
			status := "temporary_failure"
			if answer == http.StatusConflict {
				status = "hash_mismatch"
			}
			_ = json.NewEncoder(w).Encode(map[string]string{"status": status})
		}
	}))
	defer srv.Close()
	a := &Agent{addr: strings.TrimPrefix(srv.URL, "https://"), client: srv.Client(), set: access.Set{}}
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := a.Sync(ctx); err == nil {
		t.Fatal("a 503 to the confirmation was reported as success")
	}
	if err := a.Sync(ctx); err == nil {
		t.Fatal("the retried confirmation got 503 again and was reported as success")
	}
	answer = http.StatusConflict
	if err := a.Sync(ctx); err != nil {
		t.Fatalf("a hash_mismatch is not an error of Sync: %v", err)
	}
	if refused := a.Refusals(); len(refused) != 1 || refused[0] != "409 hash_mismatch" {
		t.Fatalf("refusals: %v", refused)
	}
}
