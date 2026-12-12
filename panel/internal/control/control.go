// Package control serves the node-facing control endpoint (ADR-0007,
// ADR-0019): enrollment with a one-time token, then mutual TLS where the
// node identity comes only from its verified certificate and the database
// confirms on every request that the certificate is the node's current one.
// Commands are delivered by polling (step 5b); the HTTP/2 stream with the
// same contract is step 5c.
package control

import (
	"bytes"
	"crypto/ed25519"
	"crypto/tls"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"errors"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"slices"
	"time"

	"github.com/jackc/pgx/v5/pgconn"

	"github.com/1mishots/mimas/panel/internal/accessstate"
	"github.com/1mishots/mimas/panel/internal/audit"
	"github.com/1mishots/mimas/panel/internal/commands"
	"github.com/1mishots/mimas/panel/internal/epochadvance"
	"github.com/1mishots/mimas/panel/internal/leases"
	"github.com/1mishots/mimas/panel/internal/nodes"
	"github.com/1mishots/mimas/panel/internal/pki"
	"github.com/1mishots/mimas/panel/internal/recovery"
	"github.com/1mishots/mimas/panel/internal/usage"
)

const maxBodyBytes = 64 << 10

// Supported protocol versions of the control contract; Hello picks the
// highest one both sides support.
var supported = []int{1}

// TLSConfig is TLS 1.3 only, with a server certificate issued by the panel CA
// and client certificates verified against that CA when presented. The
// certificate is renewed on a full handshake when at most seven days remain;
// existing connections keep running (ADR-0019, R17).
func TLSConfig(ca *pki.CA, names []string) (*tls.Config, error) {
	return tlsConfig(ca, names, time.Now)
}

func tlsConfig(ca *pki.CA, names []string, now func() time.Time) (*tls.Config, error) {
	// Retain the configured names, never names supplied by a ClientHello or
	// later changes to the caller's slice.
	names = slices.Clone(names)
	certs, err := newServerCertificates(ca.Certificate(), now, func(at time.Time) (tls.Certificate, error) {
		return ca.ServerCertificate(names, at)
	}, slog.Default())
	if err != nil {
		return nil, err
	}
	// NextProtos enables HTTP/2 (ADR-0007): http.Server.Serve speaks h2 on a
	// TLS listener only when the connection negotiated it by ALPN.
	return &tls.Config{
		NextProtos: []string{"h2", "http/1.1"},
		MinVersion: tls.VersionTLS13,
		// With no static Certificates, Go calls GetCertificate even without
		// SNI (nodes may connect to an IP); every full handshake checks renewal.
		GetCertificate: certs.get,
		ClientAuth:     tls.VerifyClientCertIfGiven,
		ClientCAs:      ca.Pool(),
	}, nil
}

type handler struct {
	store  *nodes.Store
	cmds   *commands.Store
	access *accessstate.Store
	usage  *usage.Store
	leases *leases.Store
	logger *slog.Logger
	timing Timing
	// recovery is the text form of the recovery public key.
	recovery string
}

// maxAcks bounds the acknowledgements in one request.
const maxAcks = 4 * commands.Window

// Timing of the HTTP/2 stream (step 5c). The values are the A0-02
// experiment parameters, not release budgets (ADR-0007).
type Timing struct {
	StreamTick    time.Duration // how often the stream re-checks the certificate and the queue
	StreamSilence time.Duration // a node that sends nothing for this long is disconnected
	StreamWrite   time.Duration // one write and flush on the stream; zero means writeTimeout
}

// DefaultTiming is used by the panel.
var DefaultTiming = Timing{StreamTick: time.Second, StreamSilence: 30 * time.Second, StreamWrite: writeTimeout}

// Handler returns the control endpoint routes with DefaultTiming.
// Stores are what the control endpoint works with.
type Stores struct {
	Nodes    *nodes.Store
	Commands *commands.Store
	Access   *accessstate.Store
	Usage    *usage.Store
	Leases   *leases.Store
	// RecoveryKey is given to every node when it enrolls (ADR-0024 п. 4).
	RecoveryKey ed25519.PublicKey
}

func Handler(s Stores, logger *slog.Logger) http.Handler {
	return NewHandler(s, logger, DefaultTiming)
}

// NewHandler returns the control endpoint routes.
func NewHandler(s Stores, logger *slog.Logger, timing Timing) http.Handler {
	if timing.StreamWrite <= 0 {
		timing.StreamWrite = writeTimeout
	}
	// Decision В9-1-а: no node enrolls without the recovery key; serve
	// refuses to start without one, so this is a programming error.
	if len(s.RecoveryKey) != ed25519.PublicKeySize {
		panic("control: the recovery public key is required")
	}
	h := &handler{store: s.Nodes, cmds: s.Commands, access: s.Access, usage: s.Usage, leases: s.Leases, logger: logger, timing: timing,
		recovery: epochadvance.FormatPublicKey(s.RecoveryKey)}
	mux := http.NewServeMux()
	mux.HandleFunc("POST /v1/stream", h.node(h.stream))
	mux.HandleFunc("POST /v1/enroll", h.enroll)
	mux.HandleFunc("POST /v1/hello", h.node(h.hello))
	mux.HandleFunc("POST /v1/heartbeat", h.node(h.heartbeat))
	mux.HandleFunc("POST /v1/commands/poll", h.node(h.poll))
	mux.HandleFunc("POST /v1/commands/ack", h.node(h.ack))
	mux.HandleFunc("POST /v1/commands/reconcile", h.node(h.reconcile))
	mux.HandleFunc("POST /v1/access/pull", h.node(h.accessPull))
	mux.HandleFunc("POST /v1/access/applied", h.node(h.accessApplied))
	mux.HandleFunc("POST /v1/usage", h.node(h.deliverUsage))
	mux.HandleFunc("POST /v1/leases", h.node(h.issueLeases))
	return mux
}

var errBadJSON = errors.New("request body must be one JSON object with known fields")

func decode(w http.ResponseWriter, r *http.Request, into any) error {
	r.Body = http.MaxBytesReader(w, r.Body, maxBodyBytes)
	data, err := io.ReadAll(r.Body)
	if err != nil {
		return err
	}
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(into); err != nil {
		return errBadJSON
	}
	var rest any
	if decoder.Decode(&rest) != io.EOF {
		return errBadJSON
	}
	return nil
}

func reply(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.Header().Set("Cache-Control", "no-store")
	w.WriteHeader(status)
	// No HTML escaping: a command payload is sent as the exact bytes its
	// checksum covers (Codex review of PR #25).
	encoder := json.NewEncoder(w)
	encoder.SetEscapeHTML(false)
	_ = encoder.Encode(body)
}

func (h *handler) fail(w http.ResponseWriter, operation string, err error) {
	var tooLarge *http.MaxBytesError
	switch {
	case errors.As(err, &tooLarge):
		reply(w, http.StatusRequestEntityTooLarge, map[string]string{"error": "too_large"})
	case errors.Is(err, errBadJSON), errors.Is(err, nodes.ErrInvalidCSR), errors.Is(err, nodes.ErrInvalid), errors.Is(err, commands.ErrInvalid),
		errors.Is(err, accessstate.ErrInvalid), errors.Is(err, usage.ErrInvalid), errors.Is(err, leases.ErrInvalid):
		reply(w, http.StatusBadRequest, map[string]string{"error": "bad_request", "message": err.Error()})
	case errors.Is(err, accessstate.ErrNotFound):
		reply(w, http.StatusNotFound, map[string]string{"error": "not_found", "message": "say hello first"})
	case errors.Is(err, accessstate.ErrReconcile):
		// §4.2: the node is at a version the panel does not have; nothing
		// is handed out until the reconciliation (step 8, ADR-0014).
		h.logger.Warn("node ahead of the panel's access state", "operation", operation)
		reply(w, http.StatusConflict, map[string]string{"error": "reconcile_required"})
	case errors.Is(err, nodes.ErrInvalidToken):
		reply(w, http.StatusUnauthorized, map[string]string{"error": "invalid_token"})
	case errors.Is(err, nodes.ErrUnauthorized):
		reply(w, http.StatusUnauthorized, map[string]string{"error": "unauthorized"})
	case errors.Is(err, nodes.ErrEpochAhead), errors.Is(err, nodes.ErrEpochBehind):
		// ADR-0014: a node at another control epoch is not served.
		h.logger.Warn("node at another control epoch", "operation", operation)
		reply(w, http.StatusConflict, map[string]string{"error": epochError(err)})
	case errors.Is(err, recovery.ErrActive):
		// ADR-0024 п. 3: after a restore nothing is handed out until the
		// reconciliation (step 9).
		reply(w, http.StatusConflict, map[string]string{"error": "recovery_mode"})
	default:
		var pg *pgconn.PgError
		sqlstate := ""
		if errors.As(err, &pg) {
			sqlstate = pg.Code
		}
		h.logger.Error("control request failed", "operation", operation, "sqlstate", sqlstate)
		reply(w, http.StatusInternalServerError, map[string]string{"error": "internal_error"})
	}
}

func (h *handler) enroll(w http.ResponseWriter, r *http.Request) {
	var in struct {
		Token string `json:"token"`
		CSR   string `json:"csr"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "enroll", err)
		return
	}
	csr, err := base64.StdEncoding.DecodeString(in.CSR)
	if err != nil {
		h.fail(w, "enroll", fmt.Errorf("%w: csr must be base64 DER", nodes.ErrInvalidCSR))
		return
	}
	cert, err := h.store.Enroll(r.Context(), in.Token, csr)
	if err != nil {
		h.fail(w, "enroll", err)
		return
	}
	nodeID, _ := pki.NodeIDFromCert(cert)
	h.logger.Info("node enrolled", "node_id", nodeID, "serial", pki.Serial(cert))
	epoch, err := h.store.Epoch(r.Context())
	if err != nil {
		h.fail(w, "enroll", err)
		return
	}
	// panel_id is the CA fingerprint (plan of step 9, Т1): a restore keeps
	// the CA, so an EpochAdvance names the panel the node enrolled with.
	reply(w, http.StatusOK, map[string]any{"node_id": nodeID, "control_epoch": epoch, "ca_fingerprint": h.store.CAFingerprint(),
		"panel_id": h.store.CAFingerprint(), "recovery_public_key": h.recovery,
		"certificate": string(pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: cert.Raw})), "not_after": cert.NotAfter.UTC()})
}

// node admits a request only with a verified client certificate that the
// database confirms as the node's current one, checked on every request.
func (h *handler) node(next func(http.ResponseWriter, *http.Request, string)) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if r.TLS == nil || len(r.TLS.VerifiedChains) == 0 || len(r.TLS.VerifiedChains[0]) == 0 {
			h.fail(w, "authorize", nodes.ErrUnauthorized)
			return
		}
		nodeID, err := h.store.Authorize(r.Context(), r.TLS.VerifiedChains[0][0])
		if err != nil {
			h.fail(w, "authorize", err)
			return
		}
		// The actor of the changes made for this node request (MIM-SEC-004).
		next(w, r.WithContext(audit.WithActor(r.Context(), audit.Actor{Kind: audit.ActorNode, ID: nodeID})), nodeID)
	}
}

// failNode answers a refused node request: a node behind the panel while it
// is in phase 2 of recovery mode gets the accepted EpochAdvance with the
// refusal (ADR-0024 п. 4, A2 step 9д). The panel only carries the file;
// the node checks the signature with the key it pinned at enrollment.
func (h *handler) failNode(w http.ResponseWriter, r *http.Request, operation string, err error) {
	if errors.Is(err, nodes.ErrEpochBehind) {
		signed, perr := h.store.PendingAdvance(r.Context(), audit.ActorFrom(r.Context()).ID)
		if perr != nil {
			h.fail(w, operation, perr)
			return
		}
		if signed != "" {
			h.logger.Warn("node at an old control epoch gets the epoch advance", "operation", operation)
			reply(w, http.StatusConflict, map[string]string{"error": "epoch_behind", "epoch_advance": signed})
			return
		}
	}
	h.fail(w, operation, err)
}

// guard re-checks the request's certificate inside each transaction that
// changes something on the node's behalf: the check above runs before the
// change and cannot see a revocation that commits in between (Codex review
// of PR #26).
func (h *handler) guard(r *http.Request) nodes.Guard {
	return h.store.Guard(r.TLS.VerifiedChains[0][0])
}

// claims checks that a node_id in the message, if any, is the certificate's.
func claims(w http.ResponseWriter, claimed, nodeID string) bool {
	if claimed != "" && claimed != nodeID {
		reply(w, http.StatusForbidden, map[string]string{"error": "identity_mismatch"})
		return false
	}
	return true
}

func (h *handler) hello(w http.ResponseWriter, r *http.Request, nodeID string) {
	var in struct {
		NodeID           string   `json:"node_id"`
		ProtocolVersions []int    `json:"protocol_versions"`
		AgentVersion     string   `json:"agent_version"`
		CommandKinds     []string `json:"command_kinds"`
		ControlEpoch     int64    `json:"control_epoch"`
		// Evidence for a restored panel (ADR-0024 п. 3); an older agent
		// sends none.
		Evidence *recovery.Evidence `json:"evidence"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "hello", err)
		return
	}
	if !claims(w, in.NodeID, nodeID) {
		return
	}
	chosen := 0
	for _, v := range in.ProtocolVersions {
		if slices.Contains(supported, v) && v > chosen {
			chosen = v
		}
	}
	if chosen == 0 {
		reply(w, http.StatusUpgradeRequired, map[string]any{"error": "unsupported_protocol", "supported": supported})
		return
	}
	// ADR-0014: the node's control epoch and heartbeat are recorded in one
	// transaction; at another epoch than the panel's the hello is answered
	// with a conflict, and every later request is refused until the epochs
	// agree.
	epoch, err := h.store.Hello(r.Context(), r.TLS.VerifiedChains[0][0], in.ControlEpoch, in.AgentVersion, chosen, in.Evidence)
	if err != nil {
		h.failNode(w, r, "hello", err)
		return
	}
	// Each hello replaces the declared kinds: an older agent that comes back
	// without a kind no longer receives it (N/N-1).
	if err := h.cmds.SetKindsAs(r.Context(), h.guard(r), nodeID, in.CommandKinds); err != nil {
		h.fail(w, "hello", err)
		return
	}
	// The first hello creates the node's engine instance (ADR-0020).
	if err := h.access.Ensure(r.Context(), h.guard(r), nodeID); err != nil {
		h.fail(w, "hello", err)
		return
	}
	reply(w, http.StatusOK, map[string]any{"node_id": nodeID, "protocol_version": chosen, "command_kinds": commands.Kinds(),
		"control_epoch": epoch})
}

func (h *handler) heartbeat(w http.ResponseWriter, r *http.Request, nodeID string) {
	var in struct {
		NodeID          string `json:"node_id"`
		ProtocolVersion int    `json:"protocol_version"`
		AgentVersion    string `json:"agent_version"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "heartbeat", err)
		return
	}
	if !claims(w, in.NodeID, nodeID) {
		return
	}
	if !slices.Contains(supported, in.ProtocolVersion) {
		reply(w, http.StatusUpgradeRequired, map[string]any{"error": "unsupported_protocol", "supported": supported})
		return
	}
	if err := h.store.HeartbeatAs(r.Context(), h.guard(r), nodeID, in.AgentVersion, in.ProtocolVersion); err != nil {
		h.fail(w, "heartbeat", err)
		return
	}
	reply(w, http.StatusOK, map[string]any{"server_time": time.Now().UTC()})
}

func (h *handler) poll(w http.ResponseWriter, r *http.Request, nodeID string) {
	var in struct {
		NodeID string `json:"node_id"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "poll", err)
		return
	}
	if !claims(w, in.NodeID, nodeID) {
		return
	}
	d, err := h.cmds.Deliver(r.Context(), h.guard(r), nodeID, nil)
	if err != nil {
		h.failNode(w, r, "poll", err)
		return
	}
	out := make([]map[string]any, 0, len(d.Commands))
	for _, c := range d.Commands {
		out = append(out, commandWire(c))
	}
	epoch, err := h.store.Epoch(r.Context())
	if err != nil {
		h.fail(w, "poll", err)
		return
	}
	body := map[string]any{"control_epoch": epoch, "commands": out, "blocked": nil,
		"floor": d.Floor, "needs_check": pendingWire(d.NeedsCheck)}
	if d.Blocked != nil {
		body["blocked"] = map[string]any{"seq": d.Blocked.Seq, "reason": d.Blocked.Reason}
	}
	reply(w, http.StatusOK, body)
}

// ack records each acknowledgement on its own and answers a status for
// each, so one refused result does not lose the others.
func (h *handler) ack(w http.ResponseWriter, r *http.Request, nodeID string) {
	var in struct {
		NodeID string `json:"node_id"`
		Acks   []struct {
			CommandID string `json:"command_id"`
			Seq       int64  `json:"seq"`
			State     string `json:"state"`
			Reason    string `json:"reason"`
		} `json:"acks"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "ack", err)
		return
	}
	if !claims(w, in.NodeID, nodeID) {
		return
	}
	if len(in.Acks) > maxAcks {
		h.fail(w, "ack", fmt.Errorf("%w: at most %d acknowledgements per request", commands.ErrInvalid, maxAcks))
		return
	}
	results := make([]map[string]any, 0, len(in.Acks))
	for _, a := range in.Acks {
		err := h.cmds.AckAs(r.Context(), h.guard(r), nodeID, commands.Ack{CommandID: a.CommandID, Seq: a.Seq, State: a.State, Reason: a.Reason})
		status, ok := ackStatus(err)
		if !ok {
			h.fail(w, "ack", err)
			return
		}
		results = append(results, map[string]any{"command_id": a.CommandID, "status": status})
	}
	reply(w, http.StatusOK, map[string]any{"results": results})
}

// reconcile records the outcomes a node established from its journal for
// commands waiting for a check (ADR-0021 Н1), each on its own with a status.
// A node that cannot establish an outcome sends nothing for that command.
func (h *handler) reconcile(w http.ResponseWriter, r *http.Request, nodeID string) {
	var in struct {
		NodeID  string `json:"node_id"`
		Results []struct {
			CommandID string `json:"command_id"`
			Seq       int64  `json:"seq"`
			State     string `json:"state"`
			Basis     string `json:"basis"`
			Reason    string `json:"reason"`
		} `json:"results"`
	}
	if err := decode(w, r, &in); err != nil {
		h.fail(w, "reconcile", err)
		return
	}
	if !claims(w, in.NodeID, nodeID) {
		return
	}
	if len(in.Results) > maxAcks {
		h.fail(w, "reconcile", fmt.Errorf("%w: at most %d results per request", commands.ErrInvalid, maxAcks))
		return
	}
	results := make([]map[string]any, 0, len(in.Results))
	for _, a := range in.Results {
		err := h.cmds.Reconcile(r.Context(), h.guard(r), nodeID,
			commands.Resolution{CommandID: a.CommandID, Seq: a.Seq, State: a.State, Basis: a.Basis, Reason: a.Reason})
		status, ok := ackStatus(err)
		if !ok {
			h.fail(w, "reconcile", err)
			return
		}
		results = append(results, map[string]any{"command_id": a.CommandID, "status": status})
	}
	reply(w, http.StatusOK, map[string]any{"results": results})
}

// pendingWire lists the commands waiting for a check.
func pendingWire(list []commands.Pending) []map[string]any {
	out := make([]map[string]any, 0, len(list))
	for _, p := range list {
		out = append(out, map[string]any{"command_id": p.ID, "seq": p.Seq})
	}
	return out
}

// commandWire is a command as both transports send it: the same fields and
// the same canonical payload bytes (ADR-0007: one contract).
func commandWire(c commands.Command) map[string]any {
	return map[string]any{"command_id": c.ID, "seq": c.Seq, "kind": c.Kind, "deadline": c.Deadline.UTC(),
		"checksum": c.Checksum, "payload": c.Payload}
}

// ackStatus maps the result of recording one acknowledgement; ok is false
// for an internal error.
func ackStatus(err error) (string, bool) {
	switch {
	case err == nil:
		return "recorded", true
	case errors.Is(err, commands.ErrInvalid):
		return "invalid", true
	case errors.Is(err, commands.ErrNotFound):
		return "not_found", true
	case errors.Is(err, commands.ErrForbidden):
		return "forbidden", true
	case errors.Is(err, commands.ErrNotDelivered):
		return "not_delivered", true
	case errors.Is(err, commands.ErrConflict):
		return "conflict", true
	}
	return "", false
}

// epochError names a control epoch conflict for the node.
func epochError(err error) string {
	if errors.Is(err, nodes.ErrEpochAhead) {
		return "epoch_ahead"
	}
	return "epoch_behind"
}
