package testagent

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/1mishots/mimas/panel/internal/access"
	"github.com/1mishots/mimas/panel/internal/leases"
)

// The node side of ADR-0013/0014 against a model panel: leases measured on
// the agent's clock from receipt, the panel's deadline only shortens them,
// renewal from half of the lifetime, expiry ends the right on this run;
// messages at another control epoch are refused.

type modelPanel struct {
	mu      sync.Mutex
	epoch   int64
	ttl     time.Duration
	expires func(now time.Time) time.Time
	denied  []leases.Denial
	now     func() time.Time
}

func (m *modelPanel) handler(w http.ResponseWriter, r *http.Request) {
	m.mu.Lock()
	defer m.mu.Unlock()
	w.Header().Set("Content-Type", "application/json")
	switch r.URL.Path {
	case "/v1/leases":
		var in struct {
			Rights []leases.Request `json:"rights"`
		}
		_ = json.NewDecoder(r.Body).Decode(&in)
		now := m.now()
		out := leases.Reply{Epoch: m.epoch, TTL: m.ttl.Milliseconds(), Leases: []leases.Lease{}, Denied: m.denied}
		for _, req := range in.Rights {
			refused := false
			for _, d := range m.denied {
				refused = refused || d.EntitlementID == req.EntitlementID
			}
			if !refused {
				out.Leases = append(out.Leases, leases.Lease{EntitlementID: req.EntitlementID, Version: req.Version,
					IssuedAt: now, ExpiresAt: m.expires(now)})
			}
		}
		_ = json.NewEncoder(w).Encode(out)
	case "/v1/access/pull":
		_ = json.NewEncoder(w).Encode(map[string]any{"control_epoch": m.epoch, "mode": "current", "seq": 0, "hash": ""})
	default:
		w.WriteHeader(404)
	}
}

// leaseAgent serves rightA and rightB, holds them in its Access State at
// version 1, and reads a clock the test moves.
func leaseAgent(t *testing.T, m *modelPanel) (*Agent, func(time.Duration)) {
	t.Helper()
	base := time.Now()
	var offset time.Duration
	var mu sync.Mutex
	clock := func() time.Time {
		mu.Lock()
		defer mu.Unlock()
		return base.Add(offset)
	}
	m.now = clock
	srv := httptest.NewTLSServer(http.HandlerFunc(m.handler))
	t.Cleanup(srv.Close)
	a := newJournalAgent()
	a.addr, a.client, a.epoch = strings.TrimPrefix(srv.URL, "https://"), srv.Client(), 1
	a.set = access.Set{
		rightA: access.NewEntry(rightA, rightB, 1, nil, nil),
		rightB: access.NewEntry(rightB, rightA, 1, nil, nil),
	}
	a.SetClock(clock)
	if err := a.StartEngine("run-1", []string{rightA, rightB}); err != nil {
		t.Fatal(err)
	}
	return a, func(d time.Duration) { mu.Lock(); offset += d; mu.Unlock() }
}

func TestALeaseIsValidThenDueThenExpiredAndEndsTheRight(t *testing.T) {
	m := &modelPanel{epoch: 1, ttl: time.Minute, expires: func(now time.Time) time.Time { return now.Add(time.Minute) }}
	a, advance := leaseAgent(t, m)
	if state, _ := a.LeaseState(rightA); state != LeaseNone || !a.RenewalDue() {
		t.Fatalf("before any lease: %s", state)
	}
	if _, err := a.RenewLeases(context.Background()); err != nil {
		t.Fatal(err)
	}
	if state, left := a.LeaseState(rightA); state != LeaseValid || left != time.Minute || a.RenewalDue() {
		t.Fatalf("fresh lease: %s %v", state, left)
	}
	advance(31 * time.Second)
	if state, _ := a.LeaseState(rightA); state != LeaseWarning || !a.RenewalDue() {
		t.Fatalf("past half of the lifetime: %s", state)
	}
	if ended, err := a.ExpireLeases(); err != nil || len(ended) != 0 {
		t.Fatalf("a lease due for renewal ended a right: %v %v", ended, err)
	}
	a.Engine.Traffic(rightA, 3, 4)
	advance(30 * time.Second)
	if state, _ := a.LeaseState(rightA); state != LeaseExpired {
		t.Fatalf("past the lifetime: %s", state)
	}
	// The node never extends a lease itself: only the panel renews it.
	ended, err := a.ExpireLeases()
	if err != nil || len(ended) != 2 {
		t.Fatalf("expired leases end the rights: %v %v", ended, err)
	}
	p := a.Pending()
	if len(p) != 2 || p[0].Kind != "final" || p[0].EntitlementID != rightA || p[0].Up != 3 {
		t.Fatalf("final readings: %+v", p)
	}
	if ev := a.LeaseEvents(); len(ev) != 2 || ev[0].State != LeaseExpired {
		t.Fatalf("local events: %+v", ev)
	}
	if ended, _ := a.ExpireLeases(); len(ended) != 0 {
		t.Fatalf("a right ended twice: %v", ended)
	}
}

// The panel's deadline is earlier than TTL (the right itself ends): the
// earlier one counts.
func TestThePanelsDeadlineOnlyShortensALease(t *testing.T) {
	m := &modelPanel{epoch: 1, ttl: time.Minute, expires: func(now time.Time) time.Time { return now.Add(10 * time.Second) }}
	a, advance := leaseAgent(t, m)
	if _, err := a.RenewLeases(context.Background()); err != nil {
		t.Fatal(err)
	}
	if _, left := a.LeaseState(rightA); left != 10*time.Second {
		t.Fatalf("remaining: %v", left)
	}
	advance(11 * time.Second)
	if state, _ := a.LeaseState(rightA); state != LeaseExpired {
		t.Fatalf("past the panel's deadline: %s", state)
	}
}

func TestALeaseBeyondTTLPlusSkewOrAlreadyOverIsRefused(t *testing.T) {
	for name, expires := range map[string]func(time.Time) time.Time{
		"beyond TTL plus skew": func(now time.Time) time.Time { return now.Add(time.Minute + MaxClockSkew + time.Second) },
		"already over":         func(now time.Time) time.Time { return now },
	} {
		m := &modelPanel{epoch: 1, ttl: time.Minute, expires: expires}
		a, _ := leaseAgent(t, m)
		if _, err := a.RenewLeases(context.Background()); !errors.Is(err, ErrBadLease) {
			t.Errorf("%s: %v", name, err)
		}
		if state, _ := a.LeaseState(rightA); state != LeaseNone {
			t.Errorf("%s: a refused lease was installed: %s", name, state)
		}
	}
}

func TestARefusalDropsTheLease(t *testing.T) {
	m := &modelPanel{epoch: 1, ttl: time.Minute, expires: func(now time.Time) time.Time { return now.Add(time.Minute) }}
	a, _ := leaseAgent(t, m)
	if _, err := a.RenewLeases(context.Background()); err != nil {
		t.Fatal(err)
	}
	m.mu.Lock()
	m.denied = []leases.Denial{{EntitlementID: rightB, Reason: leases.DeniedRevoked}}
	m.mu.Unlock()
	if denied, err := a.RenewLeases(context.Background()); err != nil || len(denied) != 1 {
		t.Fatalf("renew: %v %v", denied, err)
	}
	if state, _ := a.LeaseState(rightB); state != LeaseNone {
		t.Fatalf("a refused right keeps its lease: %s", state)
	}
	if ended, err := a.ExpireLeases(); err != nil || len(ended) != 1 || ended[0] != rightB {
		t.Fatalf("a right without a lease is ended: %v %v", ended, err)
	}
}

func TestAMessageAtAnotherEpochIsRefused(t *testing.T) {
	m := &modelPanel{epoch: 2, ttl: time.Minute, expires: func(now time.Time) time.Time { return now.Add(time.Minute) }}
	a, _ := leaseAgent(t, m)
	if _, err := a.RenewLeases(context.Background()); !errors.Is(err, ErrEpochRefused) {
		t.Fatalf("leases at another epoch: %v", err)
	}
	if state, _ := a.LeaseState(rightA); state != LeaseNone {
		t.Fatalf("a lease of another epoch was installed: %s", state)
	}
	if err := a.Sync(context.Background()); !errors.Is(err, ErrEpochRefused) {
		t.Fatalf("access state at another epoch: %v", err)
	}
}

// The panel's deadline lies later than TTL (within the clock skew): the
// lifetime measured from receipt governs.
func TestTheLifetimeFromReceiptGovernsALaterDeadline(t *testing.T) {
	m := &modelPanel{epoch: 1, ttl: time.Minute, expires: func(now time.Time) time.Time { return now.Add(time.Minute + 20*time.Second) }}
	a, advance := leaseAgent(t, m)
	if _, err := a.RenewLeases(context.Background()); err != nil {
		t.Fatal(err)
	}
	if _, left := a.LeaseState(rightA); left != time.Minute {
		t.Fatalf("remaining: %v", left)
	}
	advance(61 * time.Second)
	if state, _ := a.LeaseState(rightA); state != LeaseExpired {
		t.Fatalf("past the lifetime from receipt, before the panel's deadline: %s", state)
	}
}
