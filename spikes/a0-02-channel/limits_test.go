package channel

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"
	"time"
)

const testedEnvelopeLimit = 1 << 20

func testCommandEnvelope(n *node, seq uint64, payload json.RawMessage) Envelope {
	return Envelope{ProtocolVersion: ProtocolVersion, ControlEpoch: n.client.Agent.State().Epoch, NodeID: n.id,
		MessageID: "limit-message-" + strconv.FormatUint(seq, 10), IssuedAt: time.Now().UTC(), Type: TypeCommand,
		Command: &Command{CommandID: "limit-command-" + strconv.FormatUint(seq, 10), Seq: seq,
			Deadline: time.Now().Add(time.Minute).UTC(), Kind: "apply_access_delta", Payload: payload, Checksum: PayloadChecksum(payload)}}
}

func largeTestPayload() json.RawMessage {
	return json.RawMessage(`{"data":"` + strings.Repeat("x", testedEnvelopeLimit) + `"}`)
}

// A live stream has no EOF between frames. Keep its tail open so the test
// cannot pass merely because EOF wins a race against a queued command.
type heldLimitBody struct {
	io.Reader
	tail *quietBody
}

func (b *heldLimitBody) Close() error { return b.tail.Close() }

func TestNodeStreamRejectsOversizedEnvelopeBeforeExecution(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	base := n.client.HTTP.Transport
	data, _ := json.Marshal(testCommandEnvelope(n, 1, largeTestPayload()))
	data = append(data, '\n')
	n.client.HTTP = &http.Client{Transport: recoveryTransport(func(r *http.Request) (*http.Response, error) {
		if r.URL.Path != "/v1/stream" {
			return base.RoundTrip(r)
		}
		tail := &quietBody{ctx: r.Context(), closed: make(chan struct{})}
		return &http.Response{StatusCode: 200, ProtoMajor: 2,
			Header: http.Header{protocolHeader: []string{strconv.Itoa(ProtocolVersion)}},
			Body:   &heldLimitBody{Reader: io.MultiReader(bytes.NewReader(data), tail), tail: tail}}, nil
	})}
	before := n.client.Agent.State()
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	if err := n.client.Stream(ctx); err == nil || ctx.Err() != nil {
		t.Fatal("oversized stream frame was not refused before the parent deadline")
	}
	after := n.client.Agent.State()
	if len(n.appliedIDs()) != 0 || after.LastSeq != before.LastSeq || after.AccessStateVersion != before.AccessStateVersion || len(after.Journal) != len(before.Journal) {
		t.Fatal("oversized frame executed or changed the durable state")
	}
}

func TestPanelStreamRejectsOversizedHello(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	hello := n.client.hello()
	hello.Hello.Engine.Counters = strings.Repeat("x", testedEnvelopeLimit)
	data, _ := json.Marshal(hello)
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	request, _ := http.NewRequestWithContext(ctx, "POST", h.url+"/v1/stream", bytes.NewReader(append(data, '\n')))
	response, err := n.client.HTTP.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusRequestEntityTooLarge {
		t.Fatalf("oversized hello status=%d; want 413", response.StatusCode)
	}
	if _, exists := h.panel.NodeStatus(n.id); exists {
		t.Fatal("oversized hello changed peer state")
	}
}

func TestPanelStreamOversizedAckCannotCompleteCommand(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	ids := h.enqueue(n.id, 1)
	ack := Envelope{ProtocolVersion: ProtocolVersion, ControlEpoch: h.panel.cfg.Epoch, NodeID: n.id,
		Type: TypeAck, MessageID: "oversized-ack", IssuedAt: time.Now().UTC(),
		Ack: &Ack{CommandID: ids[0], Seq: 1, State: StateApplied, Reason: strings.Repeat("x", testedEnvelopeLimit)}}
	var body bytes.Buffer
	json.NewEncoder(&body).Encode(n.client.hello())
	json.NewEncoder(&body).Encode(ack)
	request := httptest.NewRequest("POST", "/v1/stream", &body)
	request.ProtoMajor = 2
	leaf := n.client.HTTP.Transport.(*http.Transport).TLSClientConfig.Certificates[0].Leaf
	request.TLS = &tls.ConnectionState{VerifiedChains: [][]*x509.Certificate{{leaf}}}
	h.panel.handleStream(httptest.NewRecorder(), request, n.id)
	if h.panel.CommandState(ids[0]) != StateDelivered {
		t.Fatal("oversized ACK completed or removed the command")
	}
}

func TestEnqueueRefusesOversizedCommandBeforeSequence(t *testing.T) {
	for _, payload := range []json.RawMessage{largeTestPayload(), json.RawMessage(`{"data":"` + strings.Repeat("<", testedEnvelopeLimit/3) + `"}`)} {
		h := newHarness(t, PanelConfig{})
		n := h.enroll("node-a")
		if _, err := h.panel.Enqueue(n.id, "apply_access_delta", payload); err == nil {
			t.Fatal("oversized serialized command entered the queue")
		}
		id, err := h.panel.Enqueue(n.id, "apply_access_delta", json.RawMessage(`{}`))
		if err != nil {
			t.Fatal(err)
		}
		h.panel.mu.Lock()
		pending := h.panel.queue(n.id).pending
		valid := len(pending) == 1 && pending[0].Command.Seq == 1 && pending[0].Command.CommandID == id
		h.panel.mu.Unlock()
		if !valid {
			t.Fatal("rejected command consumed a sequence or queue entry")
		}
	}
}

func TestPollOversizedEnvelopeRejectsWholeBatchBeforeExecution(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	base := n.client.HTTP.Transport
	data, _ := json.Marshal(pollResponse{Commands: []Envelope{
		testCommandEnvelope(n, 1, json.RawMessage(`{}`)), testCommandEnvelope(n, 2, largeTestPayload()),
	}})
	n.client.HTTP = &http.Client{Transport: recoveryTransport(func(r *http.Request) (*http.Response, error) {
		if r.URL.Path != "/v1/poll" {
			return base.RoundTrip(r)
		}
		return &http.Response{StatusCode: 200, ProtoMajor: 2,
			Header: http.Header{protocolHeader: []string{strconv.Itoa(ProtocolVersion)}}, Body: io.NopCloser(bytes.NewReader(data))}, nil
	})}
	if _, err := n.client.PollOnce(context.Background(), nil); err == nil {
		t.Fatal("polling accepted a frame exceeding the stream limit")
	}
	if len(n.appliedIDs()) != 0 || n.client.Agent.State().LastSeq != 0 {
		t.Fatal("polling partially applied an invalid transport batch")
	}
}

func TestPollRequestRejectsOversizedTrailingBytesBeforeMutation(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	data, _ := json.Marshal(pollRequest{Hello: n.client.hello()})
	data = append(data, strings.Repeat(" ", testedEnvelopeLimit)...)
	request, _ := http.NewRequest("POST", h.url+"/v1/poll", bytes.NewReader(data))
	response, err := n.client.HTTP.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	if response.StatusCode != 413 {
		t.Fatalf("valid prefix bypassed request cap: status=%d", response.StatusCode)
	}
	if _, exists := h.panel.NodeStatus(n.id); exists {
		t.Fatal("oversized finite request changed peer state")
	}
}

func TestEnqueuedJSONChecksumSurvivesWireEncoding(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(map[bool]string{false: "polling", true: "stream"}[stream], func(t *testing.T) {
			h := newHarness(t, PanelConfig{})
			n := h.enroll("node-a")
			id, err := h.panel.Enqueue(n.id, "apply_access_delta", json.RawMessage("{\n  \"data\": \"<tag>&\"\n}"))
			if err != nil {
				t.Fatal(err)
			}
			ctx, cancel := context.WithTimeout(context.Background(), time.Second)
			defer cancel()
			if stream {
				done := make(chan error, 1)
				go func() { done <- n.client.Stream(ctx) }()
				for ctx.Err() == nil && h.panel.CommandState(id) != StateApplied {
					time.Sleep(time.Millisecond)
				}
				cancel()
				<-done
			} else {
				acks, err := n.client.PollOnce(ctx, nil)
				if err == nil {
					_, err = n.client.PollOnce(ctx, acks)
				}
				if err != nil {
					t.Fatal(err)
				}
			}
			if h.panel.CommandState(id) != StateApplied || len(n.appliedIDs()) != 1 {
				t.Fatal("valid JSON changed checksum during wire serialization")
			}
		})
	}
}
