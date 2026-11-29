package channel

import (
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	mrand "math/rand"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

// --- test harness: a real TLS 1.3 / HTTP/2 server and real node agents ---

type harness struct {
	t     *testing.T
	ca    *CA
	reg   *Registry
	panel *Panel
	srv   *httptest.Server
	url   string
}

func newHarness(t *testing.T, cfg PanelConfig) *harness {
	t.Helper()
	now := time.Now()
	ca, err := NewCA("Mimas control CA", now)
	if err != nil {
		t.Fatal(err)
	}
	reg := NewRegistry(ca, time.Now, 24*time.Hour)
	cfg.Registry = reg
	if cfg.MaxQueue == 0 {
		cfg.MaxQueue = 64
	}
	if cfg.CommandTTL == 0 {
		cfg.CommandTTL = time.Minute
	}
	panel := NewPanel(cfg)
	cert, err := ca.IssueServer([]string{"panel.test"}, now)
	if err != nil {
		t.Fatal(err)
	}
	srv := httptest.NewUnstartedServer(panel.Handler())
	srv.Listener = BoundControlListener(srv.Listener, 256)
	srv.Config.ReadHeaderTimeout = 5 * time.Second
	srv.Config.MaxHeaderBytes = 16 << 10
	srv.EnableHTTP2 = true
	srv.TLS = ServerTLS(ca, cert)
	srv.StartTLS()
	t.Cleanup(srv.Close)
	return &harness{t: t, ca: ca, reg: reg, panel: panel, srv: srv, url: srv.URL}
}

type node struct {
	id       string
	client   *NodeClient
	mu       sync.Mutex
	applied  []string
	recovery ed25519.PrivateKey
}

func (n *node) appliedIDs() []string {
	n.mu.Lock()
	defer n.mu.Unlock()
	return append([]string(nil), n.applied...)
}

// enroll performs the real enrollment over HTTPS with the pinned CA.
func (h *harness) enroll(id string) *node {
	h.t.Helper()
	if err := h.reg.CreateNode(id); err != nil {
		h.t.Fatal(err)
	}
	tok, err := h.reg.IssueToken(id, 15*time.Minute)
	if err != nil {
		h.t.Fatal(err)
	}
	cert, pool, err := EnrollNode(context.Background(), h.url, "panel.test", tok, h.ca.Fingerprint())
	if err != nil {
		h.t.Fatalf("enroll %s: %v", id, err)
	}
	pub, priv, _ := ed25519.GenerateKey(rand.Reader)
	n := &node{id: id, recovery: priv}
	agent, err := NewAgent(AgentConfig{
		NodeID: id, Store: &MemStore{}, RecoveryPub: pub, MaxSkew: 2 * time.Minute,
		Handlers: map[string]Handler{"apply_access_delta": func(c Command, st *NodeState) error {
			n.mu.Lock()
			n.applied = append(n.applied, c.CommandID)
			n.mu.Unlock()
			st.AccessStateVersion++
			return nil
		}},
	})
	if err != nil {
		h.t.Fatal(err)
	}
	n.client = &NodeClient{BaseURL: h.url, HTTP: ControlHTTPClient(cert, pool, "panel.test"), Agent: agent, NodeID: id}
	h.t.Cleanup(n.client.Close)
	return n
}

func (h *harness) enqueue(nodeID string, k int) []string {
	h.t.Helper()
	var ids []string
	for i := 0; i < k; i++ {
		id, err := h.panel.Enqueue(nodeID, "apply_access_delta", json.RawMessage(fmt.Sprintf(`{"i":%d}`, i)))
		if err != nil {
			h.t.Fatal(err)
		}
		ids = append(ids, id)
	}
	return ids
}

func waitFor(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if cond() {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatalf("timeout waiting for %s", what)
}

func (h *harness) allIn(ids []string, state string) func() bool {
	return func() bool {
		for _, id := range ids {
			if h.panel.CommandState(id) != state {
				return false
			}
		}
		return true
	}
}

// --- tests ---

func TestStreamDeliversInOrderOverHTTP2(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	ids := h.enqueue("node-a", 3)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go n.client.Stream(ctx)
	waitFor(t, "first batch applied", h.allIn(ids, StateApplied))
	more := h.enqueue("node-a", 3) // pushed into the live stream
	waitFor(t, "pushed batch applied", h.allIn(more, StateApplied))
	if got, want := fmt.Sprint(n.appliedIDs()), fmt.Sprint(append(ids, more...)); got != want {
		t.Fatalf("order: got %s want %s", got, want)
	}
}

func TestEnrollRefusesPanelWithWrongPin(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	h.reg.CreateNode("node-a")
	tok, _ := h.reg.IssueToken("node-a", time.Minute)
	evil, _ := NewCA("evil", time.Now())
	if _, _, err := EnrollNode(context.Background(), h.url, "panel.test", tok, evil.Fingerprint()); err == nil {
		t.Fatal("enrolled against a panel that does not match the pin")
	}
	// The token was never presented to an untrusted server, so it still works.
	if _, _, err := EnrollNode(context.Background(), h.url, "panel.test", tok, h.ca.Fingerprint()); err != nil {
		t.Fatalf("legitimate enrollment after refused attempt: %v", err)
	}
}

func TestControlRequiresClientCert(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	h.enroll("node-a")
	plain := &http.Client{Transport: &http.Transport{ForceAttemptHTTP2: true,
		TLSClientConfig: &tls.Config{RootCAs: h.ca.Pool(), ServerName: "panel.test", MinVersion: tls.VersionTLS13}}}
	for _, path := range []string{"/v1/hello", "/v1/poll", "/v1/stream"} {
		resp, err := plain.Post(h.url+path, "application/json", strings.NewReader(`{}`))
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		if resp.StatusCode != http.StatusUnauthorized {
			t.Errorf("%s without client cert: status %d", path, resp.StatusCode)
		}
	}
}

func TestForeignCAClientCertRejected(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	evil, _ := NewCA("evil", time.Now())
	evilReg := NewRegistry(evil, time.Now, time.Hour)
	evilReg.CreateNode("node-a")
	tok, _ := evilReg.IssueToken("node-a", time.Minute)
	key, csr, _ := NewNodeKey()
	c, err := evilReg.Enroll(tok, csr)
	if err != nil {
		t.Fatal(err)
	}
	cl := ControlHTTPClient(tls.Certificate{Certificate: [][]byte{c.Raw}, PrivateKey: key}, h.ca.Pool(), "panel.test")
	resp, err := cl.Post(h.url+"/v1/poll", "application/json", strings.NewReader(`{}`))
	if err == nil {
		resp.Body.Close()
		if resp.StatusCode < 400 {
			t.Fatalf("certificate from a foreign CA accepted: %d", resp.StatusCode)
		}
	}
}

func TestNodeCannotImpersonateOrSeeOthers(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	a := h.enroll("node-a")
	h.enroll("node-b")
	h.enqueue("node-b", 2)
	// node-a polls normally: it must not receive node-b's commands.
	if _, err := a.client.PollOnce(context.Background(), nil); err != nil {
		t.Fatal(err)
	}
	if len(a.appliedIDs()) != 0 {
		t.Fatal("node-a executed commands addressed to node-b")
	}
	// node-a claims to be node-b in the envelope.
	a.client.NodeID = "node-b"
	if _, err := a.client.PollOnce(context.Background(), nil); !errors.Is(err, ErrUnauthorized) {
		t.Fatalf("impersonation: want ErrUnauthorized, got %v", err)
	}
}

func TestRevokedNodeLosesAccess(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	a := h.enroll("node-a")
	if _, err := a.client.PollOnce(context.Background(), nil); err != nil {
		t.Fatal(err)
	}
	h.reg.Revoke("node-a")
	a.client.HTTP.CloseIdleConnections()
	if _, err := a.client.PollOnce(context.Background(), nil); !errors.Is(err, ErrUnauthorized) {
		t.Fatalf("revoked node: want ErrUnauthorized, got %v", err)
	}
}

func TestStreamLostAckRedeliveredNotReExecuted(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	ids := h.enqueue("node-a", 1)
	dropped := false
	n.client.DropAck = func(Ack) bool {
		if dropped {
			return false
		}
		dropped = true
		return true
	}
	if err := n.client.Stream(context.Background()); !errors.Is(err, errAckDropped) {
		t.Fatalf("first session: %v", err)
	}
	if s := h.panel.CommandState(ids[0]); s != StateDelivered {
		t.Fatalf("without an ack the panel must not report success: %s", s)
	}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go n.client.Stream(ctx)
	waitFor(t, "redelivered command acknowledged", h.allIn(ids, StateApplied))
	if len(n.appliedIDs()) != 1 {
		t.Fatalf("executed %d times", len(n.appliedIDs()))
	}
}

func TestPollingLostAckRedeliveredNotReExecuted(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	ids := h.enqueue("node-a", 2)
	acks, err := n.client.PollOnce(context.Background(), nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(acks) != 2 {
		t.Fatalf("acks: %d", len(acks))
	}
	// The acks are lost: the next poll carries none.
	acks, err = n.client.PollOnce(context.Background(), nil)
	if err != nil {
		t.Fatal(err)
	}
	if h.allIn(ids, StateApplied)() {
		t.Fatal("panel marked applied without receiving an ack")
	}
	if _, err := n.client.PollOnce(context.Background(), acks); err != nil {
		t.Fatal(err)
	}
	if !h.allIn(ids, StateApplied)() || len(n.appliedIDs()) != 2 {
		t.Fatalf("states/applied after ack: %v", n.appliedIDs())
	}
}

func TestStreamAndPollingShareOneContract(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	n := h.enroll("node-a")
	first := h.enqueue("node-a", 2)
	ctx, cancel := context.WithCancel(context.Background())
	go n.client.Stream(ctx)
	waitFor(t, "stream batch", h.allIn(first, StateApplied))
	cancel()
	second := h.enqueue("node-a", 2)
	acks, err := n.client.PollOnce(context.Background(), nil)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := n.client.PollOnce(context.Background(), acks); err != nil {
		t.Fatal(err)
	}
	if !h.allIn(second, StateApplied)() {
		t.Fatal("polling did not continue the sequence started by streaming")
	}
	if got := n.client.Agent.State().LastSeq; got != 4 {
		t.Fatalf("last seq %d", got)
	}
}

func TestQueueIsBounded(t *testing.T) {
	h := newHarness(t, PanelConfig{MaxQueue: 3})
	h.enroll("node-a")
	h.enqueue("node-a", 3)
	if _, err := h.panel.Enqueue("node-a", "apply_access_delta", json.RawMessage(`{}`)); !errors.Is(err, ErrQueueFull) {
		t.Fatalf("want ErrQueueFull, got %v", err)
	}
	if _, err := h.panel.Enqueue("ghost", "apply_access_delta", json.RawMessage(`{}`)); !errors.Is(err, ErrUnknownNode) {
		t.Fatalf("want ErrUnknownNode, got %v", err)
	}
}

func TestStalePanelIsFencedByNode(t *testing.T) {
	h := newHarness(t, PanelConfig{Epoch: 0}) // e.g. restored from an old backup
	n := h.enroll("node-a")
	// The node already accepted epoch 1 from the legitimate recovery procedure.
	ea := EpochAdvance{NodeID: "node-a", NewEpoch: 1, IssuedAt: time.Now()}
	ea.Signature = ed25519.Sign(n.recovery, ea.SigningBytes())
	if _, err := n.client.Agent.Handle(Envelope{ProtocolVersion: ProtocolVersion, ControlEpoch: 1, NodeID: "node-a",
		IssuedAt: time.Now(), Type: TypeEpochAdvance, EpochAdvance: &ea}); err != nil {
		t.Fatal(err)
	}
	h.enqueue("node-a", 1)
	if _, err := n.client.PollOnce(context.Background(), nil); !errors.Is(err, ErrFenced) {
		t.Fatalf("poll: want ErrFenced, got %v", err)
	}
	if err := n.client.Stream(context.Background()); !errors.Is(err, ErrFenced) {
		t.Fatalf("stream: want ErrFenced, got %v", err)
	}
	if len(n.appliedIDs()) != 0 {
		t.Fatal("node executed commands from a stale panel")
	}
}

func TestRunFallsBackToPolling(t *testing.T) {
	h := newHarness(t, PanelConfig{StreamDisabled: true})
	n := h.enroll("node-a")
	ids := h.enqueue("node-a", 3)
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	go n.client.Run(ctx, RunConfig{BackoffBase: 10 * time.Millisecond, BackoffMax: 50 * time.Millisecond,
		PollInterval: 20 * time.Millisecond, Rand: mrand.New(mrand.NewSource(1))})
	waitFor(t, "commands applied via polling", h.allIn(ids, StateApplied))
}

func TestBackoffFullJitter(t *testing.T) {
	r := mrand.New(mrand.NewSource(42))
	base, max := 100*time.Millisecond, 5*time.Second
	seen := map[time.Duration]bool{}
	for attempt := 0; attempt < 20; attempt++ {
		ceiling := base << attempt
		if ceiling > max || ceiling <= 0 {
			ceiling = max
		}
		for i := 0; i < 50; i++ {
			d := Backoff(attempt, base, max, r)
			if d < 0 || d > ceiling {
				t.Fatalf("attempt %d: %s outside [0, %s]", attempt, d, ceiling)
			}
			seen[d] = true
		}
	}
	if len(seen) < 500 {
		t.Fatalf("not enough jitter: %d distinct delays", len(seen))
	}
}

func TestAckClaimingAnotherNodeRejected(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	a := h.enroll("node-a")
	h.enroll("node-b")
	ids := h.enqueue("node-a", 1)
	acks, err := a.client.PollOnce(context.Background(), nil)
	if err != nil || len(acks) != 1 {
		t.Fatalf("poll: %v %d", err, len(acks))
	}
	forged := acks[0]
	forged.NodeID = "node-b"
	if _, err := a.client.PollOnce(context.Background(), []Envelope{forged}); !errors.Is(err, ErrUnauthorized) {
		t.Fatalf("ack with foreign node_id: want ErrUnauthorized, got %v", err)
	}
	if h.panel.CommandState(ids[0]) == StateApplied {
		t.Fatal("forged ack changed command state")
	}
}
