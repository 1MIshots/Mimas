package channel

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

func TestGlobalAdmissionAndReadReservationsReturnOnCancel(t *testing.T) {
	for _, limits := range []ResourceLimits{{MaxActive: 1}, {MaxReadReservations: 8 << 20}} {
		limits.BodyReadTimeout = time.Second
		h := newHarness(t, PanelConfig{Limits: limits})
		a, b := h.enroll("node-a"), h.enroll("node-b")
		reader, writer := io.Pipe()
		ctx, cancel := context.WithCancel(context.Background())
		request, _ := http.NewRequestWithContext(ctx, "POST", h.url+"/v1/stream", reader)
		done := make(chan struct{})
		go func() {
			defer close(done)
			response, _ := a.client.HTTP.Do(request)
			if response != nil {
				response.Body.Close()
			}
		}()
		go writer.Write([]byte(`{`))
		waitFor(t, "reserved slow request", func() bool { return h.panel.ResourceUsage().Active == 1 })
		data, _ := json.Marshal(pollRequest{Hello: b.client.hello()})
		response := resourcePost(t, b, h.url+"/v1/poll", bytes.NewReader(data))
		response.Body.Close()
		if response.StatusCode != 503 {
			cancel()
			writer.Close()
			reader.Close()
			<-done
			t.Fatal("shared admission budget exceeded")
		}
		cancel()
		writer.Close()
		reader.Close()
		<-done
		waitFor(t, "released read reservation", func() bool { u := h.panel.ResourceUsage(); return u.Active == 0 && u.ReadReservations == 0 })
		response = resourcePost(t, b, h.url+"/v1/poll", bytes.NewReader(data))
		response.Body.Close()
		if response.StatusCode != 200 {
			t.Fatal("request cancellation leaked global capacity")
		}
	}
}

func TestAdmissionPeerTableIsBoundedAndEvictsOnlyIdle(t *testing.T) {
	var advance atomic.Int64
	base := time.Now()
	h := newHarness(t, PanelConfig{Limits: ResourceLimits{MaxPeers: 1, Clock: func() time.Time { return base.Add(time.Duration(advance.Load())) }}})
	a, b := h.enroll("node-a"), h.enroll("node-b")
	post := func(n *node, want int) {
		data, _ := json.Marshal(n.client.hello())
		response := resourcePost(t, n, h.url+"/v1/hello", bytes.NewReader(data))
		response.Body.Close()
		if response.StatusCode != want {
			t.Fatalf("peer table status=%d; want %d", response.StatusCode, want)
		}
	}
	post(a, 200)
	post(b, 503)
	if h.panel.ResourceUsage().Peers != 1 {
		t.Fatal("peer limiter map exceeded its bound")
	}
	advance.Store(int64(61 * time.Second))
	post(b, 200)
	if h.panel.ResourceUsage().Peers != 1 {
		t.Fatal("idle eviction did not preserve table bound")
	}
}

func TestFrameRateCannotRefreshHealthAfterQuota(t *testing.T) {
	h := newHarness(t, PanelConfig{Limits: ResourceLimits{FrameBurst: 1, FrameRate: .01}})
	n := h.enroll("node-a")
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	reader, writer := io.Pipe()
	defer reader.Close()
	defer writer.Close()
	encoder := json.NewEncoder(writer)
	go encoder.Encode(n.client.hello())
	request, _ := http.NewRequestWithContext(ctx, "POST", h.url+"/v1/stream", reader)
	response, err := n.client.HTTP.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	decoder := json.NewDecoder(response.Body)
	heartbeat := Envelope{ProtocolVersion: ProtocolVersion, ControlEpoch: h.panel.cfg.Epoch, NodeID: n.id, Type: TypeHeartbeat, MessageID: "first", IssuedAt: time.Now().UTC(), Heartbeat: &Heartbeat{ApplyStatus: "unknown"}}
	go encoder.Encode(heartbeat)
	var receipt Envelope
	if err := decoder.Decode(&receipt); err != nil {
		t.Fatal(err)
	}
	heartbeat.MessageID = "over-budget"
	heartbeat.IssuedAt = heartbeat.IssuedAt.Add(time.Millisecond)
	go encoder.Encode(heartbeat)
	if err := decoder.Decode(&receipt); err == nil || ctx.Err() != nil {
		t.Fatal("frame flood remained admitted")
	}
	state, _ := h.panel.NodeStatus(n.id)
	if state.Received != 1 {
		t.Fatal("over-budget heartbeat refreshed node health")
	}
}

func TestFrameReadDeadlineDoesNotBecomeStreamLifetime(t *testing.T) {
	h := newHarness(t, PanelConfig{Limits: ResourceLimits{FrameReadTimeout: 80 * time.Millisecond}})
	n := h.enroll("node-a")
	n.client.HeartbeatInterval = 15 * time.Millisecond
	n.client.HeartbeatTimeout = time.Second
	ctx, cancel := context.WithTimeout(context.Background(), 300*time.Millisecond)
	defer cancel()
	err := n.client.Stream(ctx)
	if ctx.Err() == nil || (!errors.Is(err, context.DeadlineExceeded) && !errors.Is(err, context.Canceled)) {
		t.Fatal("healthy frames failed to renew read deadline")
	}
	state, _ := h.panel.NodeStatus(n.id)
	if state.Received < 5 {
		t.Fatal("healthy stream failed to span multiple frame deadlines")
	}
}

func TestNonfinalOrWrongSequenceAckCannotReleaseQueueBudget(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	id := h.enqueue(n.id, 1)[0]
	before := h.panel.ResourceUsage().QueuedBytes
	ack := Envelope{ProtocolVersion: ProtocolVersion, ControlEpoch: h.panel.cfg.Epoch, NodeID: n.id, Type: TypeAck, Ack: &Ack{CommandID: id, Seq: 1, State: StateAccepted}}
	if err := h.panel.handleNodeMessage(n.id, ack, ProtocolVersion, nil); err != nil {
		t.Fatal(err)
	}
	if h.panel.ResourceUsage().QueuedBytes != before || h.panel.CommandState(id) != StateAccepted {
		t.Fatal("accepted ACK released unfinished work")
	}
	ack.Ack.State = StateApplied
	ack.Ack.Seq = 2
	if err := h.panel.handleNodeMessage(n.id, ack, ProtocolVersion, nil); err == nil {
		t.Fatal("wrong sequence ACK accepted")
	}
	ack.Ack.Seq = 1
	ack.Ack.State = "invented"
	if err := h.panel.handleNodeMessage(n.id, ack, ProtocolVersion, nil); err == nil {
		t.Fatal("unknown ACK state accepted")
	}
	if h.panel.ResourceUsage().QueuedBytes != before {
		t.Fatal("invalid ACK credited byte budget")
	}
	ack.Ack.State = StateApplied
	if err := h.panel.handleNodeMessage(n.id, ack, ProtocolVersion, nil); err != nil || h.panel.ResourceUsage().QueuedBytes != 0 {
		t.Fatal("final ACK did not return reserved bytes")
	}
}

func TestRunHonorsRetryAfterWithoutRequestStorm(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	var attempts atomic.Int32
	n.client.HTTP = &http.Client{Transport: recoveryTransport(func(*http.Request) (*http.Response, error) {
		attempts.Add(1)
		return &http.Response{StatusCode: 429, Header: http.Header{"Retry-After": []string{"1"}}, Body: io.NopCloser(strings.NewReader(""))}, nil
	})}
	ctx, cancel := context.WithTimeout(context.Background(), 120*time.Millisecond)
	defer cancel()
	n.client.Run(ctx, RunConfig{BackoffBase: time.Millisecond, BackoffMax: time.Millisecond})
	if attempts.Load() != 1 {
		t.Fatal("client ignored admission cooldown and repeatedly retried")
	}
}

func TestGlobalQueuedBudgetIsSharedAndNotCreditedTwice(t *testing.T) {
	h := newHarness(t, PanelConfig{Limits: ResourceLimits{MaxQueueBytes: 1000, MaxQueueBytesPerNode: 10000}})
	a, b := h.enroll("node-a"), h.enroll("node-b")
	payload := json.RawMessage(`"` + strings.Repeat("x", 400) + `"`)
	if _, err := h.panel.Enqueue(a.id, "apply_access_delta", payload); err != nil {
		t.Fatal(err)
	}
	firstCost := h.panel.ResourceUsage().QueuedBytes
	if firstCost <= 500 || firstCost > 1000 {
		t.Fatal("fixture does not isolate the global byte boundary")
	}
	if _, err := h.panel.Enqueue(b.id, "apply_access_delta", payload); !errors.Is(err, ErrQueueFull) {
		t.Fatal("shared queued budget bypassed by another identity")
	}
	acks, err := a.client.PollOnce(context.Background(), nil)
	if err != nil {
		t.Fatal(err)
	}
	if _, err = a.client.PollOnce(context.Background(), acks); err != nil {
		t.Fatal(err)
	}
	if _, err = a.client.PollOnce(context.Background(), acks); err != nil {
		t.Fatal(err)
	}
	if h.panel.ResourceUsage().QueuedBytes != 0 {
		t.Fatal("duplicate final ACK changed global credit")
	}
	if _, err := h.panel.Enqueue(b.id, "apply_access_delta", payload); err != nil {
		t.Fatal("completed command did not return global capacity")
	}
	if _, err := h.panel.Enqueue(a.id, "apply_access_delta", payload); !errors.Is(err, ErrQueueFull) {
		t.Fatal("duplicate ACK minted extra global capacity")
	}
}
