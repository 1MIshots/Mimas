package api

import (
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

// Found by the step 5c real-binary test: the control endpoint is wrapped in
// AccessLog, and its recorder hid Flush and deadlines from
// http.ResponseController, so the HTTP/2 stream closed before its first
// line. The recorder must let a handler reach the real ResponseWriter.
func TestAccessLogKeepsFlushAndDeadlinesReachable(t *testing.T) {
	results := make(chan [2]error, 1)
	h := AccessLog(slog.New(slog.NewTextHandler(io.Discard, nil)), http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		rc := http.NewResponseController(w)
		w.WriteHeader(http.StatusOK)
		results <- [2]error{rc.Flush(), rc.SetWriteDeadline(time.Now().Add(time.Second))}
	}))
	srv := httptest.NewServer(h)
	defer srv.Close()
	resp, err := http.Get(srv.URL)
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if got := <-results; got[0] != nil || got[1] != nil {
		t.Fatalf("through AccessLog: flush %v, write deadline %v", got[0], got[1])
	}
}
