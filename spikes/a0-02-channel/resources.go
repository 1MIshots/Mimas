package channel

import (
	"context"
	"errors"
	"math"
	"net"
	"net/http"
	"sync"
	"sync/atomic"
	"time"
)

// ResourceLimits are experimental A0 admission/accounting budgets.
// Byte reservations are not measurements of the Go heap or system RSS.
type ResourceLimits struct {
	BodyReadTimeout, FrameReadTimeout, WriteTimeout          time.Duration
	MaxActive, MaxActivePerNode, MaxPeers                    int
	MaxReadReservations, MaxQueueBytes, MaxQueueBytesPerNode int64
	RequestRate, GlobalRequestRate, FrameRate                float64
	RequestBurst, GlobalRequestBurst, FrameBurst             int
	MaxEnrollActive, EnrollBurst                             int
	EnrollRate                                               float64
	Clock                                                    func() time.Time
}

// BoundControlListener limits open sockets, including those not yet through
// TLS. Callers also set http.Server.ReadHeaderTimeout to bound TLS handshake.
func BoundControlListener(listener net.Listener, maximum int) net.Listener {
	if maximum <= 0 {
		maximum = 256
	}
	return &boundedListener{Listener: listener, maximum: int64(maximum)}
}

type boundedListener struct {
	net.Listener
	maximum int64
	active  atomic.Int64
}
type boundedSocket struct {
	net.Conn
	listener *boundedListener
	once     sync.Once
	err      error
}

func (listener *boundedListener) Accept() (net.Conn, error) {
	for {
		connection, err := listener.Listener.Accept()
		if err != nil {
			return nil, err
		}
		if listener.active.Add(1) > listener.maximum {
			listener.active.Add(-1)
			connection.Close()
			continue
		}
		return &boundedSocket{Conn: connection, listener: listener}, nil
	}
}
func (socket *boundedSocket) Close() error {
	socket.once.Do(func() { socket.err = socket.Conn.Close(); socket.listener.active.Add(-1) })
	return socket.err
}

func normalizedLimits(limits ResourceLimits) ResourceLimits {
	for _, setting := range []struct {
		value    *int
		fallback int
	}{
		{&limits.MaxActive, 128}, {&limits.MaxActivePerNode, 2}, {&limits.MaxPeers, 256},
		{&limits.RequestBurst, 128}, {&limits.GlobalRequestBurst, 1024}, {&limits.FrameBurst, 128},
		{&limits.MaxEnrollActive, 8}, {&limits.EnrollBurst, 64},
	} {
		if *setting.value <= 0 {
			*setting.value = setting.fallback
		}
	}
	for _, setting := range []struct {
		value    *int64
		fallback int64
	}{
		{&limits.MaxReadReservations, 512 << 20}, {&limits.MaxQueueBytes, 64 << 20}, {&limits.MaxQueueBytesPerNode, 8 << 20},
	} {
		if *setting.value <= 0 {
			*setting.value = setting.fallback
		}
	}
	for _, setting := range []struct {
		value    *float64
		fallback float64
	}{
		{&limits.RequestRate, 64}, {&limits.GlobalRequestRate, 512}, {&limits.FrameRate, 64}, {&limits.EnrollRate, 4},
	} {
		if !(*setting.value > 0) || math.IsInf(*setting.value, 0) {
			*setting.value = setting.fallback
		}
	}
	if limits.BodyReadTimeout <= 0 {
		limits.BodyReadTimeout = 5 * time.Second
	}
	if limits.FrameReadTimeout <= 0 {
		limits.FrameReadTimeout = 30 * time.Second
	}
	if limits.WriteTimeout <= 0 {
		limits.WriteTimeout = 5 * time.Second
	}
	if limits.Clock == nil {
		limits.Clock = time.Now
	}
	return limits
}

type tokenBudget struct {
	tokens  float64
	updated time.Time
}

func newTokenBudget(burst int, now time.Time) tokenBudget { return tokenBudget{float64(burst), now} }
func (budget *tokenBudget) refill(now time.Time, rate float64, burst int) {
	if elapsed := now.Sub(budget.updated); elapsed > 0 {
		budget.tokens = min(float64(burst), budget.tokens+elapsed.Seconds()*rate)
		budget.updated = now // Clock rollback cannot mint fresh tokens.
	}
}

type peerBudget struct {
	requests, frames tokenBudget
	active           int
	used             time.Time
}
type resourceGate struct {
	mu                sync.Mutex
	limits            ResourceLimits
	peers             map[string]*peerBudget
	global, enroll    tokenBudget
	active, enrolling int
	reserved          int64
}

func newResourceGate(limits ResourceLimits) *resourceGate {
	now := limits.Clock()
	return &resourceGate{limits: limits, peers: map[string]*peerBudget{}, global: newTokenBudget(limits.GlobalRequestBurst, now), enroll: newTokenBudget(limits.EnrollBurst, now)}
}

// ResourceUsage is accounting only, not a measurement or ceiling for Go RSS.
type ResourceUsage struct {
	Active, Enrolling, Peers      int
	ReadReservations, QueuedBytes int64
}

func (p *Panel) ResourceUsage() ResourceUsage {
	p.mu.Lock()
	queued := p.queuedBytes
	p.mu.Unlock()
	gate := p.resources
	gate.mu.Lock()
	defer gate.mu.Unlock()
	return ResourceUsage{gate.active, gate.enrolling, len(gate.peers), gate.reserved, queued}
}

func (gate *resourceGate) acquire(id string, stream bool) (func(), int) {
	gate.mu.Lock()
	defer gate.mu.Unlock()
	limits, now := gate.limits, gate.limits.Clock()
	if id == "" {
		gate.enroll.refill(now, limits.EnrollRate, limits.EnrollBurst)
		if gate.enroll.tokens < 1 || gate.enrolling >= limits.MaxEnrollActive {
			return nil, 429
		}
		gate.enroll.tokens--
		gate.enrolling++
		var once sync.Once
		return func() { once.Do(func() { gate.mu.Lock(); gate.enrolling--; gate.mu.Unlock() }) }, 0
	}
	peer := gate.peers[id]
	if peer == nil {
		if len(gate.peers) >= limits.MaxPeers {
			for key, old := range gate.peers {
				if old.active == 0 && now.Sub(old.used) >= time.Minute {
					delete(gate.peers, key)
				}
			}
		}
		if len(gate.peers) >= limits.MaxPeers {
			return nil, 503
		}
		peer = &peerBudget{requests: newTokenBudget(limits.RequestBurst, now), frames: newTokenBudget(limits.FrameBurst, now), used: now}
		gate.peers[id] = peer
	}
	peer.requests.refill(now, limits.RequestRate, limits.RequestBurst)
	peer.frames.refill(now, limits.FrameRate, limits.FrameBurst)
	gate.global.refill(now, limits.GlobalRequestRate, limits.GlobalRequestBurst)
	if peer.requests.tokens < 1 || peer.active >= limits.MaxActivePerNode || (stream && peer.frames.tokens < 1) {
		return nil, 429
	}
	if gate.global.tokens < 1 {
		return nil, 429
	}
	cost := int64(2 << 20)
	if stream {
		cost = 8 << 20
	}
	if gate.active >= limits.MaxActive || cost > limits.MaxReadReservations-gate.reserved {
		return nil, 503
	}
	peer.requests.tokens--
	gate.global.tokens--
	peer.active++
	peer.used = now
	gate.active++
	gate.reserved += cost
	var once sync.Once
	return func() {
		once.Do(func() {
			gate.mu.Lock()
			defer gate.mu.Unlock()
			peer.active--
			peer.used = limits.Clock()
			gate.active--
			gate.reserved -= cost
		})
	}, 0
}
func (gate *resourceGate) frame(id string) bool {
	gate.mu.Lock()
	defer gate.mu.Unlock()
	peer := gate.peers[id]
	if peer == nil {
		return false
	}
	peer.frames.refill(gate.limits.Clock(), gate.limits.FrameRate, gate.limits.FrameBurst)
	if peer.frames.tokens < 1 {
		return false
	}
	peer.frames.tokens--
	return true
}

type deadlineKey struct{}
type requestDeadlines struct{ controller *http.ResponseController }

func readDeadline(request *http.Request, deadline time.Time) error {
	if deadlines, ok := request.Context().Value(deadlineKey{}).(*requestDeadlines); ok {
		return deadlines.controller.SetReadDeadline(deadline)
	}
	return nil // Private handler unit tests bypass Handler's admission wrapper.
}
func writeDeadline(request *http.Request, deadline time.Time) error {
	if deadlines, ok := request.Context().Value(deadlineKey{}).(*requestDeadlines); ok {
		return deadlines.controller.SetWriteDeadline(deadline)
	}
	return nil
}
func (p *Panel) admitted(next func(http.ResponseWriter, *http.Request, string), id string, writer http.ResponseWriter, request *http.Request) {
	release, status := p.resources.acquire(id, request.URL.Path == "/v1/stream")
	if status != 0 {
		writer.Header().Set("Retry-After", "1")
		http.Error(writer, "control admission limited", status)
		return
	}
	defer release()
	controller := http.NewResponseController(writer)
	if err := controller.SetReadDeadline(time.Now().Add(p.cfg.Limits.BodyReadTimeout)); err != nil {
		http.Error(writer, "read deadline unavailable", 503)
		return
	}
	defer controller.SetReadDeadline(time.Time{})
	if err := controller.SetWriteDeadline(time.Now().Add(p.cfg.Limits.BodyReadTimeout + p.cfg.Limits.WriteTimeout)); err != nil {
		http.Error(writer, "write deadline unavailable", 503)
		return
	}
	defer controller.SetWriteDeadline(time.Time{})
	request = request.WithContext(context.WithValue(request.Context(), deadlineKey{}, &requestDeadlines{controller}))
	next(writer, request, id)
}

func readTimedOut(err error) bool {
	var timeout net.Error
	return errors.As(err, &timeout) && timeout.Timeout()
}
