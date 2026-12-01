package testagent

import (
	"context"
	"errors"
	"fmt"
	"maps"
	"net/http"
	"slices"
	"time"

	"github.com/1mishots/mimas/panel/internal/leases"
)

// The test agent's side of the control epoch (ADR-0014) and of
// AuthorizationLeases (ADR-0013, strict mode), the A0-06 lease rules kept
// in memory:
//
//   - the node keeps the epoch it was enrolled with and accepts a message
//     only at exactly that epoch; a higher one needs an EpochAdvance signed
//     with the offline recovery key (not in A1), a lower one is refused;
//   - a lease is accepted only if it ends in the future and no later than
//     now + TTL + 30 s (clock skew); its remaining time is measured on the
//     monotonic clock from receipt, and the panel's deadline may only
//     shorten it;
//   - from half of its lifetime a lease is due for renewal; the node never
//     extends it itself; an expired or missing lease ends the right on this
//     run: a local event and the final reading, then it is not served.
//
// Real clocks (/proc/uptime, boot_id, NTP) belong to the real agent; here
// one process stands for one boot.

var (
	// ErrEpochRefused: a message at another control epoch than the node's.
	ErrEpochRefused = errors.New("a message at another control epoch")
	ErrBadLease     = errors.New("lease refused by the node")
	// ErrLeasePartLost: a part of a renewal was not answered (a test fault).
	ErrLeasePartLost = errors.New("a part of the lease renewal was lost")
)

// MaxClockSkew bounds how far the panel's deadline may lie beyond TTL.
const MaxClockSkew = 30 * time.Second

// Lease states.
const (
	LeaseNone    = "none"
	LeaseValid   = "valid"
	LeaseWarning = "warning" // from half of the lifetime: due for renewal
	LeaseExpired = "expired"
)

// lease is an AuthorizationLease as the node holds it.
type lease struct {
	version  int64
	ttl      time.Duration
	expires  time.Time // the panel's deadline
	received time.Time // with the monotonic reading of receipt
}

// Epoch returns the control epoch the node holds.
func (a *Agent) Epoch() int64 {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.epoch
}

func (a *Agent) checkEpoch(epoch int64) error {
	if own := a.Epoch(); epoch != own {
		return fmt.Errorf("%w: message at %d, node at %d", ErrEpochRefused, epoch, own)
	}
	return nil
}

func (a *Agent) clock() time.Time {
	a.mu.Lock()
	now := a.now
	a.mu.Unlock()
	if now != nil {
		return now()
	}
	return time.Now()
}

type leaseReply struct {
	Error  string          `json:"error"`
	Epoch  int64           `json:"control_epoch"`
	TTL    int64           `json:"ttl_ms"`
	Leases []leases.Lease  `json:"leases"`
	Denied []leases.Denial `json:"denied"`
}

// RenewLeases asks the panel for leases of every right of the applied
// Access State at its version and installs what the panel issued; a right
// the panel refused loses its lease. It returns the refusals.
//
// The panel answers at most leases.MaxRequests rights per request, so the
// rights go in parts of that size (Codex review 2026-12-01: 257 rights got
// a 400 and no lease at all). Each part is installed as soon as it is
// answered; when a later part fails, the leases installed before stay and
// the rights of the failed part keep their old leases unchanged, neither
// dropped nor extended. A retry asks the panel again: only the panel issues
// a longer lease.
func (a *Agent) RenewLeases(ctx context.Context) ([]leases.Denial, error) {
	a.mu.Lock()
	var rights []leases.Request
	for _, id := range slices.Sorted(maps.Keys(a.set)) {
		rights = append(rights, leases.Request{EntitlementID: id, Version: a.set[id].Version})
	}
	fail := a.failLeasePart
	a.failLeasePart = 0
	a.mu.Unlock()
	var denied []leases.Denial
	for part, chunk := range slices.Collect(slices.Chunk(rights, leases.MaxRequests)) {
		if part+1 == fail {
			return denied, fmt.Errorf("%w: part %d", ErrLeasePartLost, part+1)
		}
		d, err := a.renewPart(ctx, chunk)
		denied = append(denied, d...)
		if err != nil {
			return denied, err
		}
	}
	return denied, nil
}

// renewPart asks for the leases of at most leases.MaxRequests rights and
// installs the answer.
func (a *Agent) renewPart(ctx context.Context, rights []leases.Request) ([]leases.Denial, error) {
	var r leaseReply
	status, err := a.post(ctx, "/v1/leases", map[string]any{"engine_instance": Instance, "rights": rights}, &r)
	switch {
	case err != nil:
		return nil, err
	case status == http.StatusConflict:
		return nil, fmt.Errorf("%w: leases refused: %s", ErrEpochRefused, r.Error)
	case status != http.StatusOK:
		return nil, fmt.Errorf("leases: %d %s", status, r.Error)
	}
	if err := a.checkEpoch(r.Epoch); err != nil {
		return nil, err
	}
	ttl := time.Duration(r.TTL) * time.Millisecond
	now := a.clock()
	if ttl <= 0 {
		return nil, fmt.Errorf("%w: ttl %v", ErrBadLease, ttl)
	}
	accepted := map[string]lease{}
	for _, l := range r.Leases {
		switch {
		case !l.ExpiresAt.After(now):
			return nil, fmt.Errorf("%w: %s already expired", ErrBadLease, l.EntitlementID)
		case l.ExpiresAt.After(now.Add(ttl + MaxClockSkew)):
			return nil, fmt.Errorf("%w: %s ends beyond TTL plus clock skew", ErrBadLease, l.EntitlementID)
		}
		accepted[l.EntitlementID] = lease{version: l.Version, ttl: ttl, expires: l.ExpiresAt, received: now}
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if a.leases == nil {
		a.leases = map[string]lease{}
	}
	for id, l := range accepted {
		if cur, ok := a.leases[id]; ok && l.version < cur.version {
			continue // an older version never replaces a newer lease
		}
		a.leases[id] = l
	}
	for _, d := range r.Denied {
		delete(a.leases, d.EntitlementID)
	}
	return r.Denied, nil
}

// FailLeasePart makes part n (from 1) of the next renewal fail before it is
// sent, as a lost connection would (a test switch).
func (a *Agent) FailLeasePart(n int) {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.failLeasePart = n
}

// LeaseState evaluates the lease of a right now: the earlier of the
// monotonic lifetime from receipt and the panel's deadline counts.
func (a *Agent) LeaseState(right string) (string, time.Duration) {
	a.mu.Lock()
	l, ok := a.leases[right]
	a.mu.Unlock()
	if !ok {
		return LeaseNone, 0
	}
	now := a.clock()
	remaining := l.ttl - now.Sub(l.received)
	if byDeadline := l.expires.Sub(now); byDeadline < remaining {
		remaining = byDeadline
	}
	switch {
	case remaining <= 0:
		return LeaseExpired, 0
	case remaining <= l.ttl/2:
		return LeaseWarning, remaining
	}
	return LeaseValid, remaining
}

// RenewalDue reports whether a lease of a served right is missing or past
// half of its lifetime.
func (a *Agent) RenewalDue() bool {
	a.mu.Lock()
	served := slices.Collect(maps.Keys(a.journal.served))
	a.mu.Unlock()
	for _, right := range served {
		if state, _ := a.LeaseState(right); state != LeaseValid {
			return true
		}
	}
	return false
}

// LeaseEvent is a local record of a lease that ended a right on this run.
type LeaseEvent struct {
	Right string
	State string
	At    time.Time
}

// ExpireLeases ends every served right whose lease is missing or expired:
// a local event and the final reading (the engine double stands for the
// removal from the engine), after which the right is not served. It
// returns the rights ended.
func (a *Agent) ExpireLeases() ([]string, error) {
	a.mu.Lock()
	served := slices.Sorted(maps.Keys(a.journal.served))
	a.mu.Unlock()
	var ended []string
	for _, right := range served {
		state, _ := a.LeaseState(right)
		if state != LeaseNone && state != LeaseExpired {
			continue
		}
		at := a.clock()
		a.mu.Lock()
		a.events = append(a.events, LeaseEvent{Right: right, State: state, At: at})
		a.mu.Unlock()
		if err := a.Finalize(right); err != nil {
			return ended, err
		}
		ended = append(ended, right)
	}
	return ended, nil
}

// LeaseEvents returns the local lease events.
func (a *Agent) LeaseEvents() []LeaseEvent {
	a.mu.Lock()
	defer a.mu.Unlock()
	return slices.Clone(a.events)
}

// SetClock replaces the agent's clock (tests of lease lifetimes).
func (a *Agent) SetClock(now func() time.Time) {
	a.mu.Lock()
	defer a.mu.Unlock()
	a.now = now
}
