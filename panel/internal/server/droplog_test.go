package server

import (
	"bytes"
	"log/slog"
	"strings"
	"testing"
	"time"
)

// A flood must not turn into a flood of log records (journald and the disk
// of a small server): at most one record per interval.
func TestDropLogWritesAtMostOneRecordPerInterval(t *testing.T) {
	var out bytes.Buffer
	logger := slog.New(slog.NewTextHandler(&out, nil))
	now := time.Date(2026, 12, 3, 12, 0, 0, 0, time.UTC)
	drop := dropLog(logger, "listen", time.Minute, func() time.Time { return now })
	for i := 0; i < 10000; i++ {
		drop("total")
	}
	if got := strings.Count(out.String(), "\n"); got != 1 {
		t.Fatalf("%d records for one interval:\n%s", got, out.String())
	}
	if !strings.Contains(out.String(), "listener=listen") || !strings.Contains(out.String(), "total=1") {
		t.Fatalf("first record: %s", out.String())
	}
	now = now.Add(time.Minute)
	drop("per_address")
	lines := strings.Split(strings.TrimSpace(out.String()), "\n")
	if len(lines) != 2 || !strings.Contains(lines[1], "total=9999") || !strings.Contains(lines[1], "per_address=1") {
		t.Fatalf("second record must count the drops since the first:\n%s", out.String())
	}
}
