package channel

import (
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"strconv"
	"strings"
	"time"
)

const protocolHeader = "Mimas-Protocol-Version"
const defaultHeartbeatInterval = 10 * time.Second
const heartbeatReceiptCapability = "heartbeat_receipt.v1"
const streamCommandWindow = 8

type peerContract struct {
	version           int
	commands          map[string]bool
	heartbeatReceipts bool
}

type negotiation struct {
	ProtocolVersion int       `json:"protocol_version"`
	ServerTime      time.Time `json:"server_time"`
	Capabilities    []string  `json:"capabilities,omitempty"`
	receivedAt      time.Time
}

// NodeStatus separates control-channel liveness from clock reliability.
type NodeStatus struct {
	LastSeen           time.Time
	IssuedAt           time.Time
	Online             bool
	TimeReliable       bool
	ObservedSkewMillis int64
	Received           uint64
	ProtocolVersion    int
	ControlEpoch       uint64
	ConfigRevision     string
	AccessStateVersion uint64
	AccessHash         string
	ApplyStatus        string
	CompatibilityError string
}

func (p *Panel) NodeStatus(nodeID string) (NodeStatus, bool) {
	p.mu.Lock()
	defer p.mu.Unlock()
	status, ok := p.health[nodeID]
	age := p.cfg.Now().Sub(status.LastSeen)
	status.Online = ok && !status.LastSeen.IsZero() && age >= 0 && age <= p.cfg.HeartbeatTimeout && status.CompatibilityError == ""
	return status, ok
}

// NormalizedAccessHash binds sorted access IDs to digests supplied by the applier.
// The applier must digest each complete normalized grant (rights, expiry,
// credential reference, engine instance); the channel never reads credentials.
func NormalizedAccessHash(entries map[string]string) (string, error) {
	canonical := make(map[string]string, len(entries))
	for id, digest := range entries {
		if id == "" || !validDigest(digest) {
			return "", errors.New("invalid access id or digest")
		}
		canonical[id] = strings.ToLower(digest)
	}
	// encoding/json sorts string map keys; values have no numbers to round.
	data, err := json.Marshal(struct {
		Domain string
		Grants map[string]string
	}{"mimas/access-digests/v1", canonical})
	if err != nil {
		return "", err
	}
	return PayloadChecksum(data), nil
}

func validDigest(value string) bool {
	if len(value) != 64 {
		return false
	}
	decoded, err := hex.DecodeString(value)
	return err == nil && len(decoded) == 32
}

func versions(configured []int) []int {
	if len(configured) == 0 {
		return []int{ProtocolVersion, PreviousProtocolVersion}
	}
	return configured
}

func (p *Panel) contract(env Envelope) (peerContract, error) {
	var result peerContract
	if env.Hello == nil {
		return result, ErrIncompatible
	}
	offers := env.Hello.ProtocolVersions
	if len(offers) == 0 {
		offers = []int{env.ProtocolVersion}
	} // frozen v1 client
	if len(offers) > 16 || len(env.Hello.CommandKinds) > 64 || len(env.Hello.Capabilities) > 128 {
		return result, ErrIncompatible
	}
	for _, local := range versions(p.cfg.SupportedVersions) {
		for _, offered := range offers {
			if supportedVersion(local) && local == offered && local > result.version {
				result.version = local
			}
		}
	}
	if result.version == 0 {
		return result, ErrIncompatible
	}
	result.commands = map[string]bool{}
	for _, capability := range env.Hello.Capabilities {
		if capability == heartbeatReceiptCapability {
			result.heartbeatReceipts = true
		}
	}
	for _, kind := range env.Hello.CommandKinds {
		if kind == "" || len(kind) > 128 {
			return peerContract{}, ErrIncompatible
		}
		result.commands[kind] = true
	}
	if result.version == PreviousProtocolVersion && len(env.Hello.CommandKinds) == 0 {
		for _, capability := range env.Hello.Capabilities {
			if capability == "access_delta.v1" {
				result.commands["apply_access_delta"] = true
			}
		}
	}
	return result, nil
}

func (p *Panel) prepareHello(env Envelope, nodeID string) (peerContract, int, string) {
	if code, message := p.checkHello(env, nodeID); code != 0 {
		if code == http.StatusUpgradeRequired {
			p.compatibilityFailure(nodeID, message)
		}
		return peerContract{}, code, message
	}
	contract, err := p.contract(env)
	if err != nil {
		p.compatibilityFailure(nodeID, "protocol version not supported")
		return contract, http.StatusUpgradeRequired, "protocol version not supported"
	}
	p.mu.Lock()
	defer p.mu.Unlock()
	status := p.health[nodeID]
	status.ProtocolVersion = contract.version
	status.CompatibilityError = ""
	for _, command := range p.queue(nodeID).pending {
		if !contract.commands[command.Command.Kind] {
			status.CompatibilityError = "pending command is not supported by node"
			p.health[nodeID] = status
			return contract, http.StatusUnprocessableEntity, status.CompatibilityError
		}
	}
	p.peers[nodeID] = contract
	p.health[nodeID] = status
	return contract, 0, ""
}

func (p *Panel) compatibilityFailure(nodeID, message string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	status := p.health[nodeID]
	status.CompatibilityError = message
	p.health[nodeID] = status
}

func (p *Panel) handleHello(w http.ResponseWriter, r *http.Request, nodeID string) {
	var env Envelope
	if json.NewDecoder(http.MaxBytesReader(w, r.Body, 64<<10)).Decode(&env) != nil {
		http.Error(w, "bad hello", 400)
		return
	}
	contract, code, message := p.prepareHello(env, nodeID)
	if code != 0 {
		http.Error(w, message, code)
		return
	}
	w.Header().Set(protocolHeader, strconv.Itoa(contract.version))
	selected := negotiation{ProtocolVersion: contract.version, ServerTime: p.cfg.Now().UTC()}
	if contract.heartbeatReceipts {
		selected.Capabilities = []string{heartbeatReceiptCapability}
	}
	json.NewEncoder(w).Encode(selected)
}

func (p *Panel) recordHeartbeat(nodeID string, env Envelope, version int) error {
	if env.NodeID != nodeID {
		return ErrIdentity
	}
	if env.ProtocolVersion != version || !supportedVersion(version) || env.ControlEpoch != p.cfg.Epoch {
		return ErrIncompatible
	}
	h := env.Heartbeat
	if h == nil || env.MessageID == "" || env.IssuedAt.IsZero() {
		return errors.New("invalid heartbeat")
	}
	if h.AccessHash != "" && !validDigest(h.AccessHash) {
		return errors.New("invalid access hash")
	}
	switch h.ApplyStatus {
	case "", "unknown", "applying", StateApplied, StateFailed, StateRejected, StateNeedsCheck, "rolled_back":
	default:
		return errors.New("invalid apply status")
	}
	now := p.cfg.Now().UTC()
	skew := now.Sub(env.IssuedAt)
	reliable := skew <= p.cfg.MaxClockSkew && skew >= -p.cfg.MaxClockSkew
	p.mu.Lock()
	defer p.mu.Unlock()
	status := p.health[nodeID]
	if !status.IssuedAt.IsZero() && !env.IssuedAt.After(status.IssuedAt) {
		return nil
	} // replay cannot refresh LastSeen
	status.LastSeen, status.IssuedAt = now, env.IssuedAt
	status.TimeReliable, status.ObservedSkewMillis = reliable, skew.Milliseconds()
	status.Received++
	status.ProtocolVersion, status.ControlEpoch = version, env.ControlEpoch
	status.ConfigRevision, status.AccessStateVersion = h.ConfigRevision, h.AccessStateVersion
	status.AccessHash, status.ApplyStatus = h.AccessHash, h.ApplyStatus
	p.health[nodeID] = status
	return nil
}

func nodeMessageError(w http.ResponseWriter, err error) {
	if errors.Is(err, ErrIdentity) {
		http.Error(w, "envelope identity mismatch", http.StatusForbidden)
		return
	}
	http.Error(w, "invalid node message", http.StatusBadRequest)
}
