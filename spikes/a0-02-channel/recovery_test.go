package channel

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestOldQueuedCommandUsesFreshDeliveryEnvelope(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(map[bool]string{false: "polling", true: "stream"}[stream], func(t *testing.T) {
			var advance atomic.Int64
			now := func() time.Time { return time.Now().Add(time.Duration(advance.Load())) }
			h := newHarness(t, PanelConfig{Now: now, CommandTTL: time.Hour})
			n := h.enroll("node-a")
			n.client.Now = now
			n.client.Agent.cfg.Now = now
			ids := h.enqueue(n.id, 1)
			advance.Store(int64(3 * time.Minute))
			ctx, cancel := context.WithTimeout(context.Background(), time.Second)
			defer cancel()
			if stream {
				done := make(chan error, 1)
				go func() { done <- n.client.Stream(ctx) }()
				for ctx.Err() == nil && !h.allIn(ids, StateApplied)() {
					time.Sleep(5 * time.Millisecond)
				}
				cancel()
				<-done
			} else {
				acks, err := n.client.PollOnce(ctx, nil)
				if err != nil {
					t.Fatal(err)
				}
				if _, err = n.client.PollOnce(ctx, acks); err != nil {
					t.Fatal(err)
				}
			}
			if !h.allIn(ids, StateApplied)() || len(n.appliedIDs()) != 1 {
				t.Fatal("valid queued command treated as clock skew after outage")
			}
		})
	}
}

func TestFreshDeliveryDoesNotExtendOriginalCommandDeadline(t *testing.T) {
	var advance atomic.Int64
	now := func() time.Time { return time.Now().Add(time.Duration(advance.Load())) }
	h := newHarness(t, PanelConfig{Now: now, CommandTTL: time.Minute})
	n := h.enroll("node-a")
	n.client.Now = now
	n.client.Agent.cfg.Now = now
	h.enqueue(n.id, 1)
	advance.Store(int64(3 * time.Minute))
	acks, err := n.client.PollOnce(context.Background(), nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(acks) != 1 || acks[0].Ack.State != StateFailed || len(n.appliedIDs()) != 0 {
		t.Fatal("expired command did not fail at original deadline")
	}
}

func TestPeerMustNegotiateHeartbeatReceipts(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	base := n.client.HTTP.Transport
	n.client.HTTP = &http.Client{Transport: recoveryTransport(func(r *http.Request) (*http.Response, error) {
		response, err := base.RoundTrip(r)
		if err != nil {
			return response, err
		}
		if strings.HasSuffix(r.URL.Path, "/hello") {
			var selected negotiation
			err = json.NewDecoder(response.Body).Decode(&selected)
			response.Body.Close()
			if err != nil {
				return nil, err
			}
			selected.Capabilities = nil
			data, _ := json.Marshal(selected)
			response.Body = io.NopCloser(bytes.NewReader(data))
			response.ContentLength = int64(len(data))
		}
		return response, nil
	})}
	if _, err := n.client.PollOnce(context.Background(), nil); !errors.Is(err, ErrIncompatible) {
		t.Fatal("peer without response proof was accepted")
	}
}

type recoveryTransport func(*http.Request) (*http.Response, error)

func (f recoveryTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

type quietBody struct {
	ctx    context.Context
	closed chan struct{}
	once   sync.Once
}

func (b *quietBody) Read(p []byte) (int, error) {
	select {
	case <-b.ctx.Done():
		return 0, b.ctx.Err()
	case <-b.closed:
		return 0, io.EOF
	}
}
func (b *quietBody) Close() error { b.once.Do(func() { close(b.closed) }); return nil }

func TestFiniteControlRequestHasOwnDeadline(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	n.client.RequestTimeout = 50 * time.Millisecond
	n.client.HTTP = &http.Client{Transport: recoveryTransport(func(r *http.Request) (*http.Response, error) { <-r.Context().Done(); return nil, r.Context().Err() })}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	_, err := n.client.PollOnce(ctx, nil)
	if err == nil || ctx.Err() != nil {
		t.Fatal("control request waited for entire parent lifetime")
	}
}

func TestSilentStreamIsClosedByHeartbeatDeadline(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	base := n.client.HTTP.Transport
	n.client.HeartbeatInterval = 20 * time.Millisecond
	n.client.HeartbeatTimeout = 100 * time.Millisecond
	n.client.HTTP = &http.Client{Transport: recoveryTransport(func(r *http.Request) (*http.Response, error) {
		if strings.HasSuffix(r.URL.Path, "/stream") {
			return &http.Response{StatusCode: 200, ProtoMajor: 2, Header: http.Header{protocolHeader: []string{strconv.Itoa(ProtocolVersion)}}, Body: &quietBody{ctx: r.Context(), closed: make(chan struct{})}}, nil
		}
		return base.RoundTrip(r)
	})}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	err := n.client.Stream(ctx)
	if !errors.Is(err, ErrPeerTimeout) || ctx.Err() != nil {
		t.Fatalf("silent peer did not trigger reconnect timeout: %v", err)
	}
}

func TestStreamHeaderWaitHasOwnDeadline(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	base := n.client.HTTP.Transport
	n.client.RequestTimeout = 150 * time.Millisecond
	n.client.HTTP = &http.Client{Transport: recoveryTransport(func(r *http.Request) (*http.Response, error) {
		if strings.HasSuffix(r.URL.Path, "/stream") {
			<-r.Context().Done()
			return nil, r.Context().Err()
		}
		return base.RoundTrip(r)
	})}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	if err := n.client.Stream(ctx); !errors.Is(err, ErrPeerTimeout) || ctx.Err() != nil {
		t.Fatalf("header wait did not time out: %v", err)
	}
}

func TestReceiptMustMatchNonceAndEpoch(t *testing.T) {
	for _, badNonce := range []bool{true, false} {
		t.Run(map[bool]string{true: "nonce", false: "epoch"}[badNonce], func(t *testing.T) {
			h := newHarness(t, PanelConfig{})
			n := h.enroll("node-a")
			n.client.HeartbeatInterval = 10 * time.Millisecond
			n.client.HeartbeatTimeout = 80 * time.Millisecond
			parent, stop := context.WithTimeout(context.Background(), time.Second)
			defer stop()
			ctx, cancel := context.WithCancelCause(parent)
			defer cancel(context.Canceled)
			out, receipts := make(chan Envelope, 16), make(chan Envelope, 1)
			done := make(chan struct{})
			go func() {
				defer close(done)
				n.client.monitorPeer(ctx, cancel, negotiation{ProtocolVersion: ProtocolVersion, ServerTime: time.Now(), receivedAt: time.Now()}, out, receipts)
			}()
			for {
				select {
				case heartbeat := <-out:
					receipt := Envelope{CorrelationID: heartbeat.MessageID, ControlEpoch: heartbeat.ControlEpoch}
					if badNonce {
						receipt.CorrelationID = "another-stream"
					} else {
						receipt.ControlEpoch++
					}
					select {
					case receipts <- receipt:
					case <-ctx.Done():
					}
				case <-done:
					if parent.Err() != nil || !errors.Is(context.Cause(ctx), ErrPeerTimeout) {
						t.Fatal("forged receipts kept silent peer alive")
					}
					return
				}
			}
		})
	}
}

func TestStreamWindowStopsDeliveryBeforeAck(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	h.enqueue(n.id, streamCommandWindow+2)
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	session, err := n.client.negotiate(ctx)
	if err != nil {
		t.Fatal(err)
	}
	reader, writer := io.Pipe()
	defer reader.Close()
	defer writer.Close()
	encoder := json.NewEncoder(writer)
	go func() { encoder.Encode(n.client.sessionHello(session.ProtocolVersion)) }()
	req, _ := http.NewRequestWithContext(ctx, "POST", h.url+"/v1/stream", reader)
	resp, err := n.client.HTTP.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	decoder := json.NewDecoder(resp.Body)
	var first Envelope
	for i := 0; i < streamCommandWindow; i++ {
		var env Envelope
		if err := decoder.Decode(&env); err != nil {
			t.Fatal(err)
		}
		if i == 0 {
			first = env
		}
	}
	next := make(chan error, 1)
	go func() { var env Envelope; next <- decoder.Decode(&env) }()
	select {
	case <-next:
		t.Fatal("server exceeded in-flight window without an ACK")
	case <-time.After(80 * time.Millisecond):
	}
	reply, err := n.client.Agent.Handle(first)
	if err != nil {
		t.Fatal(err)
	}
	if err := encoder.Encode(reply); err != nil {
		t.Fatal(err)
	}
	select {
	case err := <-next:
		if err != nil {
			t.Fatal(err)
		}
	case <-ctx.Done():
		t.Fatal("window did not reopen after ACK")
	}
}

func TestHeartbeatReceiptsContinueWhileHandlerIsBlocked(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	release := make(chan struct{})
	var once sync.Once
	unblock := func() { once.Do(func() { close(release) }) }
	defer unblock()
	original := n.client.Agent.cfg.Handlers["apply_access_delta"]
	n.client.Agent.cfg.Handlers["apply_access_delta"] = func(c Command, s *NodeState) error {
		if c.Seq == 1 {
			<-release
		}
		return original(c, s)
	}
	n.client.HeartbeatInterval = 10 * time.Millisecond
	n.client.HeartbeatTimeout = 200 * time.Millisecond
	ids := h.enqueue(n.id, 40)
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	done := make(chan error, 1)
	go func() { done <- n.client.Stream(ctx) }()
	until := time.Now().Add(time.Second)
	var status NodeStatus
	for time.Now().Before(until) {
		status, _ = h.panel.NodeStatus(n.id)
		if status.Received >= 4 {
			break
		}
		time.Sleep(5 * time.Millisecond)
	}
	unblock()
	if status.Received < 4 {
		cancel()
		<-done
		t.Fatal("busy handler blocked transport receipts")
	}
	waitFor(t, "all commands after busy handler", h.allIn(ids, StateApplied))
	cancel()
	if err := <-done; errors.Is(err, ErrPeerTimeout) {
		t.Fatal("healthy stream timed out during handler")
	}
}
