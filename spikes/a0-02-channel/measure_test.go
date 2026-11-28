package channel

import (
	"context"
	"encoding/json"
	"sort"
	"testing"
	"time"
)

// TestMeasureStreamDelivery records enqueue → applied-ack latency over the
// HTTP/2 stream on loopback (§2.1: p95 delivery to an online node ≤ 5 s).
// It is a measurement, not a capacity claim.
func TestMeasureStreamDelivery(t *testing.T) {
	if testing.Short() {
		t.Skip("measurement")
	}
	h := newHarness(t, PanelConfig{MaxQueue: 1024, Limits: ResourceLimits{FrameBurst: 1024, FrameRate: 5000}})
	n := h.enroll("node-a")
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- n.client.Stream(ctx) }()

	const total = 500
	lat := make([]time.Duration, 0, total)
	for i := 0; i < total; i++ {
		start := time.Now()
		id, err := h.panel.Enqueue("node-a", "apply_access_delta", json.RawMessage(`{}`))
		if err != nil {
			t.Fatal(err)
		}
		for h.panel.CommandState(id) != StateApplied {
			select {
			case err := <-done:
				t.Fatalf("measurement stream ended: %v", err)
			case <-ctx.Done():
				t.Fatal("measurement deadline exceeded")
			default:
				time.Sleep(50 * time.Microsecond)
			}
		}
		lat = append(lat, time.Since(start))
	}
	sort.Slice(lat, func(i, j int) bool { return lat[i] < lat[j] })
	p := func(q float64) time.Duration { return lat[int(q*float64(len(lat)-1))] }
	t.Logf("stream delivery, %d sequential commands: p50=%s p95=%s p99=%s max=%s",
		total, p(0.50), p(0.95), p(0.99), lat[len(lat)-1])
	if p(0.95) > 5*time.Second {
		t.Fatalf("p95 %s exceeds the 5 s target", p(0.95))
	}
}
