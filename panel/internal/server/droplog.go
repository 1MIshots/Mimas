package server

import (
	"log/slog"
	"sort"
	"sync"
	"time"
)

// DropLog returns a callback for Limit that writes at most one warning per
// interval for listener, with the number of connections closed for each
// reason since the previous warning. A flood of connections must not turn
// into a flood of log records that fills the disk of a small server.
func DropLog(logger *slog.Logger, listener string, interval time.Duration) func(reason string) {
	return dropLog(logger, listener, interval, time.Now)
}

func dropLog(logger *slog.Logger, listener string, interval time.Duration, now func() time.Time) func(reason string) {
	return thinnedLog(logger, "connections closed over the limit", listener, interval, now)
}

// RefusalLog is DropLog for requests refused over a rate limit (ADR-0026
// п. 12): at most one warning per interval, with the number of refusals for
// each limit since the previous one, and nothing of the requests themselves.
func RefusalLog(logger *slog.Logger, listener string, interval time.Duration) func(limit string) {
	return refusalLog(logger, listener, interval, time.Now)
}

func refusalLog(logger *slog.Logger, listener string, interval time.Duration, now func() time.Time) func(limit string) {
	return thinnedLog(logger, "requests refused over the rate limit", listener, interval, now)
}

func thinnedLog(logger *slog.Logger, message, listener string, interval time.Duration, now func() time.Time) func(reason string) {
	var mu sync.Mutex
	counts := map[string]int{}
	var last time.Time
	return func(reason string) {
		mu.Lock()
		counts[reason]++
		t := now()
		if !last.IsZero() && t.Sub(last) < interval {
			mu.Unlock()
			return
		}
		last = t
		attrs := []any{"listener", listener}
		reasons := make([]string, 0, len(counts))
		for r := range counts {
			reasons = append(reasons, r)
		}
		sort.Strings(reasons)
		for _, r := range reasons {
			attrs = append(attrs, r, counts[r])
		}
		clear(counts)
		mu.Unlock()
		logger.Warn(message, attrs...)
	}
}
