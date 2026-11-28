package channel

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func resourcePost(t *testing.T, n *node, target string, body io.Reader) *http.Response {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	t.Cleanup(cancel)
	request, _ := http.NewRequestWithContext(ctx, "POST", target, body)
	response, err := n.client.HTTP.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	return response
}

func TestSlowFirstMessageHasServerDeadline(t *testing.T) {
	h := newHarness(t, PanelConfig{Limits: ResourceLimits{BodyReadTimeout: 60 * time.Millisecond}})
	n := h.enroll("node-a")
	var dials atomic.Int32
	n.client.HTTP.Transport.(*http.Transport).DialContext = func(ctx context.Context, network, address string) (net.Conn, error) {
		dials.Add(1)
		return (&net.Dialer{}).DialContext(ctx, network, address)
	}
	reader, writer := io.Pipe()
	defer reader.Close()
	defer writer.Close()
	go func() { writer.Write([]byte(`{"type":`)) }()
	started := time.Now()
	ctx, cancel := context.WithTimeout(context.Background(), 500*time.Millisecond)
	defer cancel()
	request, _ := http.NewRequestWithContext(ctx, "POST", h.url+"/v1/stream", reader)
	response, err := n.client.HTTP.Do(request)
	if response != nil {
		response.Body.Close()
	}
	if ctx.Err() != nil || time.Since(started) > 400*time.Millisecond || (err == nil && response.StatusCode < 400) {
		t.Fatal("slow first JSON remained admitted until the client deadline")
	}
	// The timed-out HTTP/2 stream must not poison the shared connection.
	body, _ := json.Marshal(pollRequest{Hello: n.client.hello()})
	response = resourcePost(t, n, h.url+"/v1/poll", bytes.NewReader(body))
	response.Body.Close()
	if response.StatusCode != 200 {
		t.Fatal("slow stream damaged subsequent control requests")
	}
	if dials.Load() != 1 {
		t.Fatal("per-stream deadline closed the shared HTTP/2 connection")
	}
}

func TestNodeAdmissionCannotOccupyAllRequestSlots(t *testing.T) {
	h := newHarness(t, PanelConfig{Limits: ResourceLimits{BodyReadTimeout: time.Second, MaxActivePerNode: 1, MaxActive: 2}})
	a, b := h.enroll("node-a"), h.enroll("node-b")
	reader, writer := io.Pipe()
	defer reader.Close()
	defer writer.Close()
	started := make(chan struct{})
	go func() { writer.Write([]byte(`{`)); close(started) }()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	request, _ := http.NewRequestWithContext(ctx, "POST", h.url+"/v1/stream", reader)
	done := make(chan struct{})
	go func() {
		defer close(done)
		response, _ := a.client.HTTP.Do(request)
		if response != nil {
			response.Body.Close()
		}
	}()
	<-started
	defer func() { cancel(); writer.Close(); <-done }()
	// The pipe write completes when the transport has begun the request; allow
	// the server to enter its bounded body read before probing the next slot.
	waitFor(t, "admitted slow request", func() bool { return h.panel.ResourceUsage().Active == 1 })
	for _, test := range []struct {
		n      *node
		status int
	}{{a, 429}, {b, 200}} {
		data, _ := json.Marshal(pollRequest{Hello: test.n.client.hello()})
		response := resourcePost(t, test.n, h.url+"/v1/poll", bytes.NewReader(data))
		response.Body.Close()
		if response.StatusCode != test.status {
			t.Fatalf("admission status=%d; want %d", response.StatusCode, test.status)
		}
	}
}

func TestRequestRateIsPerVerifiedNodeAndRefills(t *testing.T) {
	var advance atomic.Int64
	base := time.Now()
	clock := func() time.Time { return base.Add(time.Duration(advance.Load())) }
	h := newHarness(t, PanelConfig{Limits: ResourceLimits{RequestBurst: 1, RequestRate: 1, Clock: clock}})
	a, b := h.enroll("node-a"), h.enroll("node-b")
	post := func(n *node, expected int) {
		data, _ := json.Marshal(n.client.hello())
		response := resourcePost(t, n, h.url+"/v1/hello", bytes.NewReader(data))
		response.Body.Close()
		if response.StatusCode != expected {
			t.Fatalf("rate status=%d; want %d", response.StatusCode, expected)
		}
	}
	post(a, 200)
	post(a, 429)
	post(b, 200)
	advance.Store(int64(time.Second))
	post(a, 200)
}

func TestQueuedByteBudgetRejectsBeforeSequenceAndReleases(t *testing.T) {
	h := newHarness(t, PanelConfig{Limits: ResourceLimits{MaxQueueBytes: 1800, MaxQueueBytesPerNode: 1000}})
	a, b := h.enroll("node-a"), h.enroll("node-b")
	payload := json.RawMessage(`"` + strings.Repeat("x", 400) + `"`)
	first, err := h.panel.Enqueue(a.id, "apply_access_delta", payload)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := h.panel.Enqueue(a.id, "apply_access_delta", payload); !errors.Is(err, ErrQueueFull) {
		t.Fatal("one node exceeded its byte budget")
	}
	second, err := h.panel.Enqueue(b.id, "apply_access_delta", payload)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := h.panel.Enqueue(b.id, "apply_access_delta", json.RawMessage(`{}`)); !errors.Is(err, ErrQueueFull) {
		t.Fatal("nodes exceeded the shared queued byte budget")
	}
	acks, err := a.client.PollOnce(context.Background(), nil)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = a.client.PollOnce(context.Background(), acks); err != nil {
		t.Fatal(err)
	}
	// A duplicate final ACK must not credit the same bytes twice.
	if _, err = a.client.PollOnce(context.Background(), acks); err != nil {
		t.Fatal(err)
	}
	next, err := h.panel.Enqueue(a.id, "apply_access_delta", payload)
	if err != nil {
		t.Fatal("final ACK did not return queue capacity")
	}
	h.panel.mu.Lock()
	pending := h.panel.queue(a.id).pending
	correct := len(pending) == 1 && pending[0].Command.CommandID == next && pending[0].Command.Seq == 2
	h.panel.mu.Unlock()
	if !correct || h.panel.CommandState(first) != StateApplied || h.panel.CommandState(second) != StateQueued {
		t.Fatal("budget refusal consumed sequence or changed another node")
	}
}

func TestSocketBudgetIncludesUnhandshakenConnections(t *testing.T) {
	raw, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	listener := BoundControlListener(raw, 1)
	defer listener.Close()
	accepted := make(chan net.Conn, 2)
	go func() {
		for {
			c, err := listener.Accept()
			if err != nil {
				return
			}
			accepted <- c
		}
	}()
	first, err := net.Dial("tcp", raw.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer first.Close()
	server := <-accepted
	defer server.Close()
	second, err := net.Dial("tcp", raw.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer second.Close()
	second.SetReadDeadline(time.Now().Add(150 * time.Millisecond))
	var one [1]byte
	_, err = second.Read(one[:])
	if err == nil {
		t.Fatal("excess socket was not refused")
	}
	if timeout, ok := err.(net.Error); ok && timeout.Timeout() {
		t.Fatal("unhandshaken socket occupied another slot")
	}
	select {
	case c := <-accepted:
		c.Close()
		t.Fatal("over-budget socket escaped admission")
	default:
	}
	server.Close()
	first.Close()
	third, err := net.Dial("tcp", raw.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer third.Close()
	select {
	case c := <-accepted:
		c.Close()
	case <-time.After(time.Second):
		t.Fatal("closed socket did not return its slot")
	}
}
