package channel

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestQuietCurrentStreamHasFrameDeadline(t *testing.T) {
	h := newHarness(t, PanelConfig{Limits: ResourceLimits{FrameReadTimeout: 60 * time.Millisecond}})
	n := h.enroll("node-a")
	ctx, cancel := context.WithTimeout(context.Background(), 400*time.Millisecond)
	defer cancel()
	r, w := io.Pipe()
	defer r.Close()
	defer w.Close()
	go json.NewEncoder(w).Encode(n.client.hello())
	request, _ := http.NewRequestWithContext(ctx, "POST", h.url+"/v1/stream", r)
	response, err := n.client.HTTP.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	stop := context.AfterFunc(ctx, func() { w.Close(); r.Close(); response.Body.Close() })
	defer stop()
	var frame Envelope
	if err := json.NewDecoder(response.Body).Decode(&frame); err == nil || ctx.Err() != nil {
		t.Fatal("silent current stream ignored its frame deadline")
	}
	waitFor(t, "silent stream released", func() bool { return h.panel.ResourceUsage().Active == 0 })
}

func TestLegacyWithoutReceiptsKeepsIdleStream(t *testing.T) {
	h := newHarness(t, PanelConfig{Limits: ResourceLimits{FrameReadTimeout: 20 * time.Millisecond, BodyReadTimeout: 50 * time.Millisecond}})
	n := h.enroll("node-a")
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	r, w := io.Pipe()
	defer r.Close()
	defer w.Close()
	go json.NewEncoder(w).Encode(oldV2Hello(time.Now()))
	request, _ := http.NewRequestWithContext(ctx, "POST", h.url+"/v1/stream", r)
	response, err := n.client.HTTP.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	time.Sleep(100 * time.Millisecond)
	ids := h.enqueue(n.id, 1)
	var frame Envelope
	if err := json.NewDecoder(response.Body).Decode(&frame); err != nil || frame.Command == nil || frame.Command.CommandID != ids[0] {
		t.Fatal("new deadline policy disconnected an idle previous peer")
	}
}

func TestActivePeerCannotBeEvictedForAnotherIdentity(t *testing.T) {
	var advance atomic.Int64
	base := time.Now()
	gate := newResourceGate(normalizedLimits(ResourceLimits{MaxPeers: 1, Clock: func() time.Time { return base.Add(time.Duration(advance.Load())) }}))
	release, status := gate.acquire("node-a", true)
	if status != 0 {
		t.Fatal(status)
	}
	defer release()
	advance.Store(int64(2 * time.Minute))
	if other, status := gate.acquire("node-b", false); status != 503 {
		if other != nil {
			other()
		}
		t.Fatal("active identity was evicted from limiter table")
	}
}

func TestGlobalRequestRateAppliesAcrossIdentities(t *testing.T) {
	var advance atomic.Int64
	base := time.Now()
	h := newHarness(t, PanelConfig{Limits: ResourceLimits{GlobalRequestBurst: 1, GlobalRequestRate: 1, Clock: func() time.Time { return base.Add(time.Duration(advance.Load())) }}})
	a, b := h.enroll("node-a"), h.enroll("node-b")
	post := func(n *node, want int) {
		body, _ := json.Marshal(n.client.hello())
		response := resourcePost(t, n, h.url+"/v1/hello", bytes.NewReader(body))
		response.Body.Close()
		if response.StatusCode != want {
			t.Fatalf("global rate status=%d; want %d", response.StatusCode, want)
		}
	}
	post(a, 200)
	post(b, 429)
	advance.Store(int64(time.Second))
	post(b, 200)
}

func TestEnrollmentStormCannotConsumeAuthenticatedBudget(t *testing.T) {
	h := newHarness(t, PanelConfig{Limits: ResourceLimits{EnrollBurst: 1, EnrollRate: .01}})
	n := h.enroll("node-a")
	response := resourcePost(t, n, h.url+"/v1/enroll", strings.NewReader(`{}`))
	response.Body.Close()
	if response.StatusCode != 429 {
		t.Fatal("public enrollment budget was not enforced")
	}
	body, _ := json.Marshal(n.client.hello())
	response = resourcePost(t, n, h.url+"/v1/hello", bytes.NewReader(body))
	response.Body.Close()
	if response.StatusCode != 200 {
		t.Fatal("public enrollment exhausted existing node's budget")
	}
}

func TestSlowResponseConsumerReturnsStreamSlot(t *testing.T) {
	h := newHarness(t, PanelConfig{Limits: ResourceLimits{WriteTimeout: 80 * time.Millisecond}})
	n := h.enroll("node-a")
	payload, _ := json.Marshal(strings.Repeat("x", 850<<10))
	for i := 0; i < 8; i++ {
		if _, err := h.panel.Enqueue(n.id, "apply_access_delta", payload); err != nil {
			t.Fatal(err)
		}
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	r, w := io.Pipe()
	defer r.Close()
	defer w.Close()
	go json.NewEncoder(w).Encode(n.client.hello())
	request, _ := http.NewRequestWithContext(ctx, "POST", h.url+"/v1/stream", r)
	response, err := n.client.HTTP.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	// Do not read the multi-MiB response. The peer's flow-control window fills.
	deadline := time.Now().Add(time.Second)
	for time.Now().Before(deadline) && h.panel.ResourceUsage().Active != 0 {
		time.Sleep(5 * time.Millisecond)
	}
	if h.panel.ResourceUsage().Active != 0 {
		t.Fatal("slow consumer held a stream slot beyond its write deadline")
	}
}
