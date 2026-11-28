package channel

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"testing"
	"time"
)

// The v2 client before receipt support (ee9ee3a) advertised these fields but
// did not understand heartbeat_receipt. This fixture tests that additive
// capability negotiation does not send a new message to an old reader.
func oldV2Hello(now time.Time) Envelope {
	return Envelope{ProtocolVersion: 2, NodeID: "node-a", MessageID: "legacy-v2-hello", IssuedAt: now.UTC(), Type: TypeHello,
		Hello: &Hello{ProtocolVersions: []int{2, 1}, CommandKinds: []string{"apply_access_delta"}, Capabilities: []string{"transport.poll", "transport.stream", "access_delta.v1"}}}
}

func TestPreviousV2PeerWithoutReceiptCapabilityStillWorks(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	hello := oldV2Hello(time.Now())
	data, _ := json.Marshal(hello)
	req, _ := http.NewRequestWithContext(ctx, "POST", h.url+"/v1/hello", bytes.NewReader(data))
	response, err := n.client.HTTP.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	var selected negotiation
	if err := json.NewDecoder(response.Body).Decode(&selected); err != nil {
		response.Body.Close()
		t.Fatal(err)
	}
	response.Body.Close()
	if selected.ProtocolVersion != 2 || hasCapability(selected.Capabilities, heartbeatReceiptCapability) {
		t.Fatal("server offered unrequested receipt capability")
	}
	reader, writer := io.Pipe()
	defer reader.Close()
	defer writer.Close()
	encoder := json.NewEncoder(writer)
	go func() { encoder.Encode(hello) }()
	req, _ = http.NewRequestWithContext(ctx, "POST", h.url+"/v1/stream", reader)
	response, err = n.client.HTTP.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	if response.StatusCode != 200 {
		t.Fatal("previous v2 stream rejected")
	}
	heartbeat := Envelope{ProtocolVersion: 2, NodeID: n.id, MessageID: "legacy-one-way-heartbeat", IssuedAt: time.Now().UTC(), Type: TypeHeartbeat, Heartbeat: &Heartbeat{ApplyStatus: "unknown"}}
	if err := encoder.Encode(heartbeat); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "previous v2 heartbeat", func() bool { s, _ := h.panel.NodeStatus(n.id); return s.Received == 1 })
	decoded := make(chan Envelope, 1)
	decodeErrors := make(chan error, 1)
	go func() {
		var env Envelope
		err := json.NewDecoder(response.Body).Decode(&env)
		if err != nil {
			decodeErrors <- err
			return
		}
		decoded <- env
	}()
	select {
	case <-decoded:
		t.Fatal("server sent unknown response to old reader")
	case err := <-decodeErrors:
		t.Fatal(err)
	case <-time.After(40 * time.Millisecond):
	}
	ids := h.enqueue(n.id, 1)
	var command Envelope
	select {
	case command = <-decoded:
	case err := <-decodeErrors:
		t.Fatal(err)
	case <-ctx.Done():
		t.Fatal("old reader did not receive command")
	}
	if command.Type != TypeCommand || command.ProtocolVersion != 2 {
		t.Fatal("old reader received incompatible frame")
	}
	reply, err := n.client.Agent.Handle(command)
	if err != nil {
		t.Fatal(err)
	}
	if err := encoder.Encode(reply); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "previous v2 applied ACK", h.allIn(ids, StateApplied))
}
