// Package testagent is a test double of the node agent (A1 step 6,
// ADR-0020). It enrolls with a one-time token, says hello, keeps the HTTP/2
// stream, applies Access State deltas and snapshots, checks the hash of
// every version and confirms what it applied. Faults can be injected to
// exercise reconciliation. It is used by tests only and is not part of the
// mimas-panel program; it has no engine and no journal (step 7).
package testagent

import (
	"bufio"
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/ed25519"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"regexp"
	"sync"
	"time"

	"github.com/1mishots/mimas/panel/internal/access"
	"github.com/1mishots/mimas/panel/internal/epochadvance"
	"github.com/1mishots/mimas/panel/internal/recovery"
)

// Instance is the engine instance the agent reports (A1: one per node).
const Instance = "xray"

// Agent is one test node.
type Agent struct {
	addr   string
	roots  *x509.CertPool
	NodeID string
	client *http.Client

	mu       sync.Mutex
	set      access.Set
	seq      int64
	hash     string
	garble   bool     // apply the next delta without its ops (a lost change)
	modes    []string // what each pull answered, for tests
	applied  []int64  // versions confirmed to the panel
	refusals []string // errors the panel answered to confirmations
	// recorded is the version the panel last recorded as applied; current
	// means the sets match, not that the confirmation arrived (Codex review
	// of PR #27), so a version above it is confirmed again.
	recorded int64

	// Engine is the double of the engine's per-right counters (step 7).
	Engine  *Engine
	journal journal
	loseAck bool
	// failLeasePart: the part of the next lease renewal that fails (a test switch).
	failLeasePart int

	// Commands run at most once (ADR-0021 У3).
	commands commandJournal

	// Pinned at enrollment (ADR-0024 п. 4): the panel this node belongs to
	// and the key that alone may raise its control epoch. No later reply
	// of the panel changes them.
	panelID     string
	recoveryKey ed25519.PublicKey

	// Control epoch and leases (step 8).
	epoch  int64
	leases map[string]lease
	events []LeaseEvent
	now    func() time.Time
}

// Enroll registers a node with its one-time token over TLS that trusts only
// roots, and returns the agent with its new certificate.
func Enroll(ctx context.Context, addr string, roots *x509.CertPool, token string) (*Agent, error) {
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		return nil, err
	}
	csr, err := x509.CreateCertificateRequest(rand.Reader, &x509.CertificateRequest{Subject: pkix.Name{CommonName: "node"}}, key)
	if err != nil {
		return nil, err
	}
	a := &Agent{addr: addr, roots: roots, set: access.Set{}, Engine: &Engine{}, journal: journal{maxQueue: 4096}}
	a.client = a.newClient(nil)
	var out struct {
		NodeID      string `json:"node_id"`
		Epoch       int64  `json:"control_epoch"`
		Certificate string `json:"certificate"`
		PanelID     string `json:"panel_id"`
		RecoveryKey string `json:"recovery_public_key"`
	}
	if status, err := a.post(ctx, "/v1/enroll", map[string]string{"token": token, "csr": base64.StdEncoding.EncodeToString(csr)}, &out); err != nil || status != 200 {
		return nil, fmt.Errorf("enroll: %d %v", status, err)
	}
	block, _ := pem.Decode([]byte(out.Certificate))
	if block == nil {
		return nil, errors.New("enroll: no certificate in the reply")
	}
	a.NodeID = out.NodeID
	if out.Epoch < 1 {
		return nil, errors.New("enroll: no control epoch in the reply")
	}
	a.epoch = out.Epoch
	// Without the recovery key the node could never accept a new epoch
	// after a restore (decision В9-1-а): such an enrollment is refused.
	recoveryKey, err := epochadvance.ParsePublicKey(out.RecoveryKey)
	if err != nil {
		return nil, fmt.Errorf("enroll: %w", err)
	}
	if !panelIDForm.MatchString(out.PanelID) {
		return nil, errors.New("enroll: panel_id must be 64 lower-case hex digits")
	}
	a.panelID, a.recoveryKey = out.PanelID, recoveryKey
	a.client = a.newClient(&tls.Certificate{Certificate: [][]byte{block.Bytes}, PrivateKey: key})
	return a, nil
}

var panelIDForm = regexp.MustCompile(`^[0-9a-f]{64}$`)

// PanelID is the panel_id pinned at enrollment.
func (a *Agent) PanelID() string { return a.panelID }

// RecoveryKey is the recovery public key pinned at enrollment.
func (a *Agent) RecoveryKey() ed25519.PublicKey { return a.recoveryKey }

func (a *Agent) newClient(cert *tls.Certificate) *http.Client {
	cfg := &tls.Config{RootCAs: a.roots, MinVersion: tls.VersionTLS13}
	if host, _, err := net.SplitHostPort(a.addr); err == nil {
		cfg.ServerName = host
	}
	if cert != nil {
		cfg.Certificates = []tls.Certificate{*cert}
	}
	return &http.Client{Transport: &http.Transport{TLSClientConfig: cfg, ForceAttemptHTTP2: true}, Timeout: 0}
}

// post sends JSON and decodes a JSON reply into out (if not nil).
func (a *Agent) post(ctx context.Context, path string, body, out any) (int, error) {
	data, err := json.Marshal(body)
	if err != nil {
		return 0, err
	}
	req, err := http.NewRequestWithContext(ctx, "POST", "https://"+a.addr+path, bytes.NewReader(data))
	if err != nil {
		return 0, err
	}
	req.Header.Set("Content-Type", "application/json")
	resp, err := a.client.Do(req)
	if err != nil {
		return 0, err
	}
	defer resp.Body.Close()
	if out != nil {
		// A refusal has a JSON body too; a reply that is not JSON is an
		// error only on success.
		if err := json.NewDecoder(resp.Body).Decode(out); err != nil && resp.StatusCode < 300 {
			return resp.StatusCode, err
		}
	}
	_, _ = io.Copy(io.Discard, resp.Body)
	return resp.StatusCode, nil
}

// Evidence is what the node knows, for a restored panel (ADR-0024 п. 3,
// п. 5): the highest command number it accepted, its last usage batch and
// the confirmed Access State of its engine instance.
func (a *Agent) Evidence() recovery.Evidence {
	a.mu.Lock()
	defer a.mu.Unlock()
	command := a.commands.hwm
	for seq := range a.commands.done {
		command = max(command, seq)
	}
	state := recovery.AccessEvidence{Instance: Instance, Version: a.seq}
	if a.seq > 0 {
		state.Hash = a.hash
	}
	// The batches up to the first pending one were acknowledged and dropped.
	acked := a.journal.nextSeq
	if len(a.journal.pending) > 0 {
		acked = a.journal.pending[0].Seq - 1
	}
	return recovery.Evidence{CommandSeq: command, UsageCounterEpoch: a.journal.epoch, UsageSeq: a.journal.nextSeq, UsageAcked: acked,
		AccessStates: []recovery.AccessEvidence{state}}
}

// ReplayHello sends a previously captured hello without adopting an
// advance or changing the test node's own epoch.
func (a *Agent) ReplayHello(ctx context.Context, epoch int64, evidence recovery.Evidence) (int, refusal, error) {
	var out refusal
	status, err := a.post(ctx, "/v1/hello", map[string]any{"control_epoch": epoch, "protocol_versions": []int{1}, "agent_version": "testagent",
		"command_kinds": []string{"ping"}, "evidence": evidence}, &out)
	return status, out, err
}

// Hello declares the protocol and the command kinds and reports the
// node's evidence.
//
// A refusal at an old epoch may carry the EpochAdvance of a restored panel
// (ADR-0024 п. 4, A2 step 9д): the node checks it, takes the new epoch and
// says hello again at it.
func (a *Agent) Hello(ctx context.Context) error {
	for range 2 {
		status, out, err := a.ReplayHello(ctx, a.Epoch(), a.Evidence())
		if err != nil || status == 200 {
			return err
		}
		if took, err := a.adoptFrom(out); err != nil || !took {
			return errors.Join(fmt.Errorf("hello: %d", status), err)
		}
	}
	return errors.New("hello: refused after an epoch advance")
}

type pullReply struct {
	Error   string            `json:"error"`
	Epoch   int64             `json:"control_epoch"`
	Mode    string            `json:"mode"`
	Seq     int64             `json:"seq"`
	Hash    string            `json:"hash"`
	Deltas  []delta           `json:"deltas"`
	Entries []json.RawMessage `json:"entries"`
}

type delta struct {
	Seq  int64       `json:"seq"`
	Ops  []access.Op `json:"ops"`
	Hash string      `json:"hash"`
}

// ErrReconcile: the panel refused to hand out anything (409).
var ErrReconcile = errors.New("the panel requires reconciliation")

// Sync pulls until the panel answers current: applies a snapshot or the
// deltas, checks the hash after every version and confirms what it applied.
// A delta that does not apply or whose hash differs leaves the agent at that
// version with its own hash, so the next pull answers with a snapshot. On
// current a version the panel has not recorded yet is confirmed again; a
// confirmation the panel did not take for a temporary reason is an error,
// and the next Sync retries it.
func (a *Agent) Sync(ctx context.Context) error {
	for range 50 {
		a.mu.Lock()
		seq, hash := a.seq, a.hash
		a.mu.Unlock()
		var r pullReply
		status, err := a.post(ctx, "/v1/access/pull", map[string]any{"engine_instance": Instance, "seq": seq, "hash": hash}, &r)
		switch {
		case err != nil:
			return err
		case status == http.StatusConflict && r.Error == "reconcile_required":
			return ErrReconcile
		case status == http.StatusConflict:
			return fmt.Errorf("%w: pull refused: %s", ErrEpochRefused, r.Error)
		case status != 200:
			return fmt.Errorf("pull: %d", status)
		}
		if err := a.checkEpoch(r.Epoch); err != nil {
			return err
		}
		a.mu.Lock()
		a.modes = append(a.modes, r.Mode)
		a.mu.Unlock()
		switch r.Mode {
		case "current":
			a.mu.Lock()
			unrecorded := a.seq > a.recorded
			a.mu.Unlock()
			if unrecorded {
				return a.confirm(ctx)
			}
			return nil
		case "snapshot":
			if err := a.applySnapshot(r); err != nil {
				return err
			}
		case "deltas":
			a.applyDeltas(r.Deltas)
		default:
			return fmt.Errorf("pull: unknown mode %q", r.Mode)
		}
		if err := a.confirm(ctx); err != nil {
			return err
		}
	}
	return errors.New("sync did not converge in 50 pulls")
}

func (a *Agent) applySnapshot(r pullReply) error {
	entries := make([]access.Entry, 0, len(r.Entries))
	for _, raw := range r.Entries {
		var e access.Entry
		decoder := json.NewDecoder(bytes.NewReader(raw))
		decoder.DisallowUnknownFields()
		if err := decoder.Decode(&e); err != nil {
			return fmt.Errorf("snapshot entry: %w", err)
		}
		entries = append(entries, e)
	}
	set, err := access.FromEntries(entries)
	if err != nil {
		return err
	}
	if set.Hash() != r.Hash {
		return fmt.Errorf("snapshot hash %s, computed %s", r.Hash, set.Hash())
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	a.set, a.seq, a.hash = set, r.Seq, r.Hash
	return nil
}

func (a *Agent) applyDeltas(deltas []delta) {
	a.mu.Lock()
	defer a.mu.Unlock()
	for _, d := range deltas {
		if d.Seq != a.seq+1 {
			return
		}
		ops := d.Ops
		if a.garble {
			a.garble, ops = false, nil
		}
		next, err := a.set.Apply(ops)
		if err != nil {
			// The sets diverged: keep the version, mark the hash so the
			// panel answers with a snapshot.
			a.seq, a.hash = d.Seq, a.set.Hash()
			return
		}
		a.set, a.seq, a.hash = next, d.Seq, next.Hash()
		if a.hash != d.Hash {
			return // the panel sees our hash on the next pull and sends a snapshot
		}
	}
}

// confirm reports the current version; the panel records it only if the
// hash is its hash of that version.
func (a *Agent) confirm(ctx context.Context) error {
	a.mu.Lock()
	seq, hash := a.seq, a.hash
	a.mu.Unlock()
	if seq == 0 {
		return nil
	}
	var out struct {
		Status string `json:"status"`
	}
	status, err := a.post(ctx, "/v1/access/applied", map[string]any{"engine_instance": Instance, "seq": seq, "hash": hash}, &out)
	if err != nil {
		return err
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	switch {
	case status == 200 && out.Status == "recorded":
		a.applied = append(a.applied, seq)
		a.recorded = max(a.recorded, seq)
		return nil
	case status == http.StatusConflict:
		// hash_mismatch or stale: the panel answers the next pull with a
		// snapshot; nothing to retry.
		a.refusals = append(a.refusals, fmt.Sprintf("%d %s", status, out.Status))
		return nil
	default:
		return fmt.Errorf("confirmation of version %d not recorded: %d %s", seq, status, out.Status)
	}
}

// State returns the agent's version, hash and a copy of its set.
func (a *Agent) State() (int64, string, access.Set) {
	a.mu.Lock()
	defer a.mu.Unlock()
	out := make(access.Set, len(a.set))
	for k, v := range a.set {
		out[k] = v
	}
	return a.seq, a.hash, out
}

// Modes returns what each pull answered, in order.
func (a *Agent) Modes() []string {
	a.mu.Lock()
	defer a.mu.Unlock()
	return append([]string(nil), a.modes...)
}

// Refusals returns the confirmations the panel did not record.
func (a *Agent) Refusals() []string {
	a.mu.Lock()
	defer a.mu.Unlock()
	return append([]string(nil), a.refusals...)
}

// LoseState simulates a restart without a journal: version 0, empty set.
func (a *Agent) LoseState() {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.set, a.seq, a.hash = access.Set{}, 0, ""
}

// GarbleNextDelta makes the next delta advance the version without its ops:
// a change lost on the node.
func (a *Agent) GarbleNextDelta() {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.garble = true
}

// Stream keeps the HTTP/2 stream until ctx ends or the panel closes it,
// answering heartbeats every interval and calling Sync on every access
// notification. It returns the close reason the panel sent, if any.
func (a *Agent) Stream(ctx context.Context, interval time.Duration) (string, error) {
	pr, pw := io.Pipe()
	defer pw.Close()
	req, err := http.NewRequestWithContext(ctx, "POST", "https://"+a.addr+"/v1/stream", pr)
	if err != nil {
		return "", err
	}
	req.Header.Set("Content-Type", "application/x-ndjson")
	resp, err := a.client.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 || resp.ProtoMajor != 2 {
		return "", fmt.Errorf("stream: %d over %s", resp.StatusCode, resp.Proto)
	}
	var writeMu sync.Mutex
	send := func(v any) {
		data, _ := json.Marshal(v)
		writeMu.Lock()
		defer writeMu.Unlock()
		_, _ = pw.Write(append(data, '\n'))
	}
	go func() {
		ticker := time.NewTicker(interval)
		defer ticker.Stop()
		n := 0
		for {
			send(map[string]any{"type": "heartbeat", "nonce": fmt.Sprintf("n%d", n), "agent_version": "testagent", "protocol_version": 1})
			n++
			select {
			case <-ctx.Done():
				return
			case <-ticker.C:
			}
		}
	}()
	scanner := bufio.NewScanner(resp.Body)
	scanner.Buffer(make([]byte, 0, 1<<16), 1<<16)
	for scanner.Scan() {
		var m struct {
			Type      string    `json:"type"`
			Reason    string    `json:"reason"`
			CommandID string    `json:"command_id"`
			Seq       int64     `json:"seq"`
			Epoch     int64     `json:"control_epoch"`
			Deadline  time.Time `json:"deadline"`
			Status    string    `json:"status"`
			// EpochAdvance: the file of a restored panel (A2 step 9д).
			EpochAdvance string `json:"epoch_advance"`
		}
		if err := json.Unmarshal(scanner.Bytes(), &m); err != nil {
			return "", err
		}
		switch m.Type {
		case "close":
			return m.Reason, nil
		case "epoch_advance":
			// Taken here; the panel closes the stream, and the node says
			// hello at the new epoch before it comes back.
			if err := a.AdoptAdvance(m.EpochAdvance); err != nil {
				return "", err
			}
		case "access":
			if err := a.Sync(ctx); err != nil && ctx.Err() == nil {
				return "", err
			}
		case "command":
			// Run at most once: epoch, high-water mark and deadline (ADR-0021 У3).
			state, _, err := a.ApplyCommand(CommandMsg{ID: m.CommandID, Seq: m.Seq, Epoch: m.Epoch, Deadline: m.Deadline})
			if err != nil {
				continue
			}
			send(map[string]any{"type": "ack", "command_id": m.CommandID, "seq": m.Seq, "state": state})
		case "ack_result":
			if m.Status == "recorded" {
				a.ConfirmCommand(m.CommandID)
			}
		}
	}
	if ctx.Err() != nil {
		return "", nil
	}
	return "", scanner.Err()
}
