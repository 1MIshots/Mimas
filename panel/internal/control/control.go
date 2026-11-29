// Package control serves the node-facing control endpoint (ADR-0007,
// ADR-0019): enrollment with a one-time token, then mutual TLS where the
// node identity comes only from its verified certificate and the database
// confirms on every request that the certificate is the node's current one.
// The command channel (ordered delivery, ACK, redelivery) is step 5b.
package control

import (
	"bytes"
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

	"github.com/1mishots/mimas/panel/internal/nodes"
	"github.com/1mishots/mimas/panel/internal/pki"
)

const maxBodyBytes = 64 << 10

// Supported protocol versions of the control contract; Hello picks the
// highest one both sides support.
var supported = []int{1}

// TLSConfig is TLS 1.3 only, with a server certificate issued by the panel CA
// and client certificates verified against that CA when presented.
func TLSConfig(ca *pki.CA, names []string) (*tls.Config, error) {
	cert, err := ca.ServerCertificate(names, time.Now())
	if err != nil {
		return nil, err
	}
	// NextProtos enables HTTP/2 (ADR-0007): http.Server.Serve speaks h2 on a
	// TLS listener only when the connection negotiated it by ALPN.
	return &tls.Config{
		NextProtos:   []string{"h2", "http/1.1"},
		MinVersion:   tls.VersionTLS13,
		Certificates: []tls.Certificate{cert},
		ClientAuth:   tls.VerifyClientCertIfGiven,
		ClientCAs:    ca.Pool(),
	}, nil
}

type handler struct {
	store  *nodes.Store
	logger *slog.Logger
}

// Handler returns the control endpoint routes.
func Handler(store *nodes.Store, logger *slog.Logger) http.Handler {
	h := &handler{store: store, logger: logger}
	mux := http.NewServeMux()
	mux.HandleFunc("POST /v1/enroll", h.enroll)
	mux.HandleFunc("POST /v1/hello", h.node(h.hello))
	mux.HandleFunc("POST /v1/heartbeat", h.node(h.heartbeat))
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
	_ = json.NewEncoder(w).Encode(body)
}

func (h *handler) fail(w http.ResponseWriter, operation string, err error) {
	var tooLarge *http.MaxBytesError
	switch {
	case errors.As(err, &tooLarge):
		reply(w, http.StatusRequestEntityTooLarge, map[string]string{"error": "too_large"})
	case errors.Is(err, errBadJSON), errors.Is(err, nodes.ErrInvalidCSR), errors.Is(err, nodes.ErrInvalid):
		reply(w, http.StatusBadRequest, map[string]string{"error": "bad_request", "message": err.Error()})
	case errors.Is(err, nodes.ErrInvalidToken):
		reply(w, http.StatusUnauthorized, map[string]string{"error": "invalid_token"})
	case errors.Is(err, nodes.ErrUnauthorized):
		reply(w, http.StatusUnauthorized, map[string]string{"error": "unauthorized"})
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
	reply(w, http.StatusOK, map[string]any{"node_id": nodeID, "ca_fingerprint": h.store.CAFingerprint(),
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
		next(w, r, nodeID)
	}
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
		NodeID           string `json:"node_id"`
		ProtocolVersions []int  `json:"protocol_versions"`
		AgentVersion     string `json:"agent_version"`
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
	if err := h.store.Heartbeat(r.Context(), nodeID, in.AgentVersion, chosen); err != nil {
		h.fail(w, "hello", err)
		return
	}
	reply(w, http.StatusOK, map[string]any{"node_id": nodeID, "protocol_version": chosen})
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
	if err := h.store.Heartbeat(r.Context(), nodeID, in.AgentVersion, in.ProtocolVersion); err != nil {
		h.fail(w, "heartbeat", err)
		return
	}
	reply(w, http.StatusOK, map[string]any{"server_time": time.Now().UTC()})
}
