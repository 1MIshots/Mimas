package channel

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"reflect"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"time"
)

func paddedWireEnvelope(t *testing.T, size int) []byte {
	t.Helper()
	env := Envelope{Type: TypeHeartbeat, MessageID: ""}
	base, err := json.Marshal(env)
	if err != nil || size < len(base) {
		t.Fatal("invalid test frame size")
	}
	env.MessageID = strings.Repeat("x", size-len(base))
	data, err := json.Marshal(env)
	if err != nil || len(data) != size {
		t.Fatal("incorrect test frame size")
	}
	return data
}

func TestEnvelopeReaderBoundaryAndCumulativeStream(t *testing.T) {
	frame := paddedWireEnvelope(t, testedEnvelopeLimit)
	pretty := Envelope{Type: TypeHello, MessageID: "юникод \\ \" {} []\n"}
	indented, _ := json.MarshalIndent(pretty, "", "  ")
	stream := io.MultiReader(bytes.NewReader(frame), strings.NewReader("\r\n"), bytes.NewReader(frame), bytes.NewReader(indented))
	decoder := newEnvelopeDecoder(stream)
	for i := 0; i < 3; i++ {
		var env Envelope
		if err := decoder.Decode(&env); err != nil {
			t.Fatalf("valid message %d refused: %v", i, err)
		}
		if i == 2 && env.MessageID != pretty.MessageID {
			t.Fatal("string escaping or multiline framing corrupted the message")
		}
	}
	if err := decoder.Decode(&Envelope{}); !errors.Is(err, io.EOF) {
		t.Fatal("stream EOF not preserved")
	}
}

type countedWireReader struct {
	io.Reader
	bytes int
}

func (reader *countedWireReader) Read(p []byte) (int, error) {
	n, err := reader.Reader.Read(p)
	reader.bytes += n
	return n, err
}

func TestEnvelopeReaderStopsBeforeDecodingOversizedValue(t *testing.T) {
	for _, input := range [][]byte{paddedWireEnvelope(t, testedEnvelopeLimit+1), []byte(`{"message_id":"` + strings.Repeat("x", 2*testedEnvelopeLimit))} {
		reader := &countedWireReader{Reader: bytes.NewReader(input)}
		env := Envelope{MessageID: "unchanged"}
		err := newEnvelopeDecoder(reader).Decode(&env)
		if !errors.Is(err, ErrMessageTooLarge) || env.MessageID != "unchanged" {
			t.Fatal("oversized/incomplete value reached typed JSON decoding")
		}
		if reader.bytes > testedEnvelopeLimit+4096 {
			t.Fatal("reader consumed an unbounded frame before refusing it")
		}
	}
}

func TestEnvelopeReaderRejectsPaddingAndTruncation(t *testing.T) {
	for _, input := range []string{`{"message_id":"unfinished`, `{"hello":[}`, `[]`, strings.Repeat(" ", 4097) + `{}`} {
		if err := newEnvelopeDecoder(strings.NewReader(input)).Decode(&Envelope{}); err == nil {
			t.Fatal("malformed or unbounded padding accepted")
		}
	}
}

func TestEnvelopeWriterRefusesBeforeWriting(t *testing.T) {
	var buffer bytes.Buffer
	var env Envelope
	if err := json.Unmarshal(paddedWireEnvelope(t, testedEnvelopeLimit+1), &env); err != nil {
		t.Fatal(err)
	}
	if err := writeEnvelope(&buffer, env); !errors.Is(err, ErrMessageTooLarge) || buffer.Len() != 0 {
		t.Fatal("oversized outbound message was partially written")
	}
}

func TestBoundedPollingDrainsQueueWithoutStrandingCommands(t *testing.T) {
	for _, scenario := range []struct {
		name, padding string
		count, first  int
	}{{"count", "small", 20, 8}, {"bytes", strings.Repeat("x", 850<<10), 6, 4}} {
		t.Run(scenario.name, func(t *testing.T) {
			h := newHarness(t, PanelConfig{})
			n := h.enroll("node-a")
			payload, _ := json.Marshal(scenario.padding)
			var ids []string
			for i := 0; i < scenario.count; i++ {
				id, err := h.panel.Enqueue(n.id, "apply_access_delta", payload)
				if err != nil {
					t.Fatal(err)
				}
				ids = append(ids, id)
			}
			body, _ := json.Marshal(pollRequest{Hello: n.client.hello()})
			request, _ := http.NewRequest("POST", h.url+"/v1/poll", bytes.NewReader(body))
			response, err := n.client.HTTP.Do(request)
			if err != nil {
				t.Fatal(err)
			}
			data, err := io.ReadAll(io.LimitReader(response.Body, (4<<20)+1))
			response.Body.Close()
			if err != nil || len(data) > 4<<20 {
				t.Fatal("poll reply exceeds byte budget")
			}
			var first pollResponse
			if err := json.Unmarshal(data, &first); err != nil || len(first.Commands) != scenario.first {
				t.Fatal("poll batch did not obey both count and byte budgets")
			}
			for i, id := range ids {
				want := StateQueued
				if i < scenario.first {
					want = StateDelivered
				}
				if h.panel.CommandState(id) != want {
					t.Fatal("unsent command was marked delivered")
				}
			}
			var acks []Envelope
			for attempts := 0; attempts < 10 && !h.allIn(ids, StateApplied)(); attempts++ {
				acks, err = n.client.PollOnce(context.Background(), acks)
				if err != nil || len(acks) > 8 {
					t.Fatal("bounded polling did not progress")
				}
			}
			if !h.allIn(ids, StateApplied)() || len(n.appliedIDs()) != scenario.count || int(n.client.Agent.State().LastSeq) != scenario.count {
				t.Fatal("bounded batch lost, duplicated or stranded a command")
			}
		})
	}
}

func TestPollBatchCountRefusedBeforeAnyApplication(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	var commands []Envelope
	for i := uint64(1); i <= 9; i++ {
		commands = append(commands, testCommandEnvelope(n, i, json.RawMessage(`{}`)))
	}
	data, _ := json.Marshal(pollResponse{Commands: commands})
	if _, err := readPollResponse(bytes.NewReader(data)); !errors.Is(err, ErrMessageTooLarge) {
		t.Fatal("poll accepted more than eight envelopes")
	}
	data, _ = json.Marshal(pollRequest{Hello: n.client.hello(), Acks: commands})
	request, _ := http.NewRequest("POST", h.url+"/v1/poll", bytes.NewReader(data))
	response, err := n.client.HTTP.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	response.Body.Close()
	if response.StatusCode != 413 {
		t.Fatal("oversized ACK batch accepted")
	}
	if _, exists := h.panel.NodeStatus(n.id); exists {
		t.Fatal("invalid batch changed peer state")
	}
}

func TestEnrollmentTrailingJSONDoesNotConsumeToken(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	if err := h.reg.CreateNode("node-a"); err != nil {
		t.Fatal(err)
	}
	token, _ := h.reg.IssueToken("node-a", time.Minute)
	_, csr, _ := NewNodeKey()
	data, _ := json.Marshal(enrollRequest{Token: token, CSR: csr})
	request, _ := http.NewRequest("POST", h.url+"/v1/enroll", bytes.NewReader(append(data, []byte(`{}`)...)))
	client := &http.Client{Transport: &http.Transport{TLSClientConfig: h.srv.Client().Transport.(*http.Transport).TLSClientConfig.Clone()}}
	// Use the same CA pin and SAN verifier as the actual enrollment helper.
	client.Transport.(*http.Transport).TLSClientConfig.InsecureSkipVerify = true
	client.Transport.(*http.Transport).TLSClientConfig.VerifyPeerCertificate = PinnedVerifier(h.ca.Fingerprint(), "panel.test")
	defer client.CloseIdleConnections()
	response, err := client.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	response.Body.Close()
	if response.StatusCode != 400 {
		t.Fatal("enrollment accepted trailing JSON")
	}
	if _, _, err := EnrollNode(context.Background(), h.url, "panel.test", token, h.ca.Fingerprint()); err != nil {
		t.Fatal("invalid request consumed its one-time token")
	}
}

func TestRunStopsOnOversizeInsteadOfRetrying(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	var attempts atomic.Int32
	n.client.HTTP = &http.Client{Transport: recoveryTransport(func(r *http.Request) (*http.Response, error) {
		attempts.Add(1)
		return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(strings.Repeat(" ", 65<<10)))}, nil
	})}
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	err := n.client.Run(ctx, RunConfig{BackoffBase: time.Millisecond, BackoffMax: time.Millisecond})
	if !errors.Is(err, ErrMessageTooLarge) || attempts.Load() != 1 || ctx.Err() != nil {
		t.Fatal("invalid oversized peer response caused repeated reconnects")
	}
}

func TestOversizedLocalHelloRefusedBeforeHTTP(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	n.client.Agent.state.ConfigRevision = strings.Repeat("x", 65<<10)
	var attempts atomic.Int32
	n.client.HTTP = &http.Client{Transport: recoveryTransport(func(r *http.Request) (*http.Response, error) {
		attempts.Add(1)
		return nil, errors.New("unexpected HTTP request")
	})}
	if _, err := n.client.PollOnce(context.Background(), nil); !errors.Is(err, ErrMessageTooLarge) || attempts.Load() != 0 {
		t.Fatal("oversized local Hello reached HTTP transport")
	}
}

func TestOversizedEnrollmentRefusedBeforeDial(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	var attempts atomic.Int32
	dialer := &net.Dialer{Control: func(string, string, syscall.RawConn) error {
		attempts.Add(1)
		return errors.New("unexpected enrollment dial")
	}}
	_, _, err := EnrollNodeWithDialer(context.Background(), h.url, "panel.test", strings.Repeat("x", 17<<10), h.ca.Fingerprint(), dialer)
	if !errors.Is(err, ErrMessageTooLarge) || attempts.Load() != 0 {
		t.Fatal("oversized local enrollment reached network dial")
	}
}

func FuzzEnvelopeFraming(f *testing.F) {
	for _, seed := range []string{`{}`, `{"message_id":"escaped\\\"{}[]","hello":{"capabilities":["x"]}}`, "{\n\"type\":\"heartbeat\"\n}", `{"command":{"payload":[1,{"x":"я"}]}}`, `{"unfinished":"`} {
		f.Add([]byte(seed))
	}
	f.Fuzz(func(t *testing.T, data []byte) {
		data = bytes.TrimSpace(data)
		if len(data) == 0 || len(data) > testedEnvelopeLimit || data[0] != '{' {
			return
		}
		var want Envelope
		expectedError := json.Unmarshal(data, &want)
		var got Envelope
		err := newEnvelopeDecoder(bytes.NewReader(data)).Decode(&got)
		if expectedError == nil && (err != nil || !reflect.DeepEqual(got, want)) {
			t.Fatal("bounded framing changed valid JSON envelope semantics")
		}
	})
}
