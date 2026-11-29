// mimas-channel-soak is a closed A0 experiment: one Panel, independent mTLS
// node identities, durable journals and a TCP relay that can discard traffic.
package main

import (
	"bytes"
	"context"
	"crypto/ed25519"
	"crypto/rand"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"path/filepath"
	"runtime"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	channel "github.com/1mishots/mimas/spikes/a0-02-channel"
)

type config struct {
	Nodes, Grants                                                              int
	Duration, CommandEvery, Heartbeat, PeerTimeout, RequestTimeout, MaxBackoff time.Duration
	IdleAt, IdleFor, BlackholeAt, BlackholeFor                                 time.Duration
	Directory                                                                  string
}
type stats struct {
	DurationSeconds                                  float64 `json:"duration_seconds"`
	Nodes                                            int     `json:"nodes"`
	EmulatedGrants                                   int     `json:"emulated_grants"`
	Enqueued, Applied, Executions, Unique            int
	HealthyCommands, DisruptedCommands               int
	HealthyP50MS, HealthyP95MS, HealthyMaxMS         float64
	DisruptedP95MS                                   float64
	PeakOffline                                      int     `json:"peak_offline"`
	RecoveryAllOnlineMS                              float64 `json:"recovery_all_online_ms"`
	ConnectionsOpened, ForcedACKLoss, Heartbeats     uint64
	BlackholeNewConnections                          uint64
	PeakRSSBytes, PeakHeapBytes, StateBytes          uint64
	ProcessCPUPercent                                float64 `json:"process_cpu_percent_of_available_cores"`
	LogicalCPUs, GoMaxProcs                          int
	HeartbeatMS, CommandEveryMS, BlackholeMS, IdleMS int64
	GoVersion                                        string
	SourceCommit, OS, Arch                           string
	HostMemoryBytes                                  uint64
	Scope                                            string
}
type sample struct {
	ElapsedSeconds           float64
	Applied, Pending, Online int
	RSSBytes, HeapBytes      uint64
}
type pending struct {
	at        time.Time
	disrupted bool
}

type diskStore struct{ dir string }

func (s diskStore) Load() (channel.NodeState, error) {
	var state channel.NodeState
	data, err := os.ReadFile(filepath.Join(s.dir, "journal.json"))
	if err != nil {
		return state, err
	}
	err = json.Unmarshal(data, &state)
	return state, err
}
func (s diskStore) Save(state channel.NodeState) error {
	data, err := json.Marshal(state)
	if err != nil {
		return err
	}
	file, err := os.CreateTemp(s.dir, ".journal-")
	if err != nil {
		return err
	}
	defer os.Remove(file.Name())
	if _, err = file.Write(data); err == nil {
		err = file.Sync()
	}
	if closeErr := file.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return err
	}
	if err = os.Rename(file.Name(), filepath.Join(s.dir, "journal.json")); err != nil {
		return err
	}
	dir, err := os.Open(s.dir)
	if err != nil {
		return err
	}
	defer dir.Close()
	return dir.Sync()
}

type trackedConn struct {
	net.Conn
	once    sync.Once
	onClose func()
}

func (c *trackedConn) Close() error { err := c.Conn.Close(); c.once.Do(c.onClose); return err }

type sockets struct {
	mu     sync.Mutex
	active map[*trackedConn]bool
	opened atomic.Uint64
}

func (s *sockets) dial(ctx context.Context, network, address string) (net.Conn, error) {
	c, err := (&net.Dialer{Timeout: 5 * time.Second}).DialContext(ctx, network, address)
	if err != nil {
		return nil, err
	}
	w := &trackedConn{Conn: c}
	w.onClose = func() { s.mu.Lock(); delete(s.active, w); s.mu.Unlock() }
	s.mu.Lock()
	s.active[w] = true
	s.mu.Unlock()
	s.opened.Add(1)
	return w, nil
}
func (s *sockets) closeAll() {
	s.mu.Lock()
	list := make([]*trackedConn, 0, len(s.active))
	for c := range s.active {
		list = append(list, c)
	}
	s.mu.Unlock()
	for _, c := range list {
		c.Close()
	}
}

type relay struct {
	listener  net.Listener
	backend   string
	blackhole atomic.Bool
	mu        sync.Mutex
	conns     map[net.Conn]bool
	done      chan struct{}
	wg        sync.WaitGroup
}

func newRelay(backend string) (*relay, error) {
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return nil, err
	}
	r := &relay{listener: l, backend: backend, conns: map[net.Conn]bool{}, done: make(chan struct{})}
	go func() {
		defer close(r.done)
		for {
			c, err := l.Accept()
			if err != nil {
				return
			}
			r.wg.Add(1)
			go r.bridge(c)
		}
	}()
	return r, nil
}
func (r *relay) bridge(client net.Conn) {
	defer r.wg.Done()
	backend, err := net.DialTimeout("tcp", r.backend, time.Second)
	if err != nil {
		client.Close()
		return
	}
	r.mu.Lock()
	r.conns[client] = true
	r.conns[backend] = true
	r.mu.Unlock()
	defer func() {
		client.Close()
		backend.Close()
		r.mu.Lock()
		delete(r.conns, client)
		delete(r.conns, backend)
		r.mu.Unlock()
	}()
	copyDone := make(chan struct{}, 2)
	copyTraffic := func(dst, src net.Conn) {
		defer func() { copyDone <- struct{}{} }()
		buffer := make([]byte, 32768)
		for {
			n, err := src.Read(buffer)
			if n > 0 && !r.blackhole.Load() {
				if _, writeErr := io.Copy(dst, bytes.NewReader(buffer[:n])); writeErr != nil {
					return
				}
			}
			if err != nil {
				return
			}
		}
	}
	go copyTraffic(client, backend)
	go copyTraffic(backend, client)
	<-copyDone
	client.Close()
	backend.Close()
	<-copyDone
}
func (r *relay) Close() {
	r.listener.Close()
	<-r.done
	r.mu.Lock()
	list := make([]net.Conn, 0, len(r.conns))
	for c := range r.conns {
		list = append(list, c)
	}
	r.mu.Unlock()
	for _, c := range list {
		c.Close()
	}
	r.wg.Wait()
}

type node struct {
	id, dir  string
	client   *channel.NodeClient
	sockets  *sockets
	cancel   context.CancelFunc
	done     chan error
	lost     atomic.Bool
	expected uint64
}

func newNode(ctx context.Context, panel *channel.Panel, registry *channel.Registry, ca *channel.CA, baseURL string, index int, cfg config) (*node, error) {
	n := &node{id: fmt.Sprintf("soak-%03d", index), dir: filepath.Join(cfg.Directory, fmt.Sprintf("node-%03d", index)), sockets: &sockets{active: map[*trackedConn]bool{}}, done: make(chan error, 1)}
	if err := os.MkdirAll(n.dir, 0700); err != nil {
		return nil, err
	}
	if _, err := os.Stat(filepath.Join(n.dir, "journal.json")); !os.IsNotExist(err) {
		return nil, errors.New("fresh test directory required")
	}
	if err := registry.CreateNode(n.id); err != nil {
		return nil, err
	}
	token, err := registry.IssueToken(n.id, 10*time.Minute)
	if err != nil {
		return nil, err
	}
	cert, pool, err := channel.EnrollNode(ctx, baseURL, "panel.test", token, ca.Fingerprint())
	if err != nil {
		return nil, errors.New("test enrollment failed")
	}
	grants := make(map[string]string, cfg.Grants)
	for i := 0; i < cfg.Grants; i++ {
		grants[fmt.Sprintf("grant-%05d", index*cfg.Grants+i)] = channel.PayloadChecksum([]byte(fmt.Sprintf("fixture-permission-%d", i)))
	}
	hash, _ := channel.NormalizedAccessHash(grants)
	store := diskStore{n.dir}
	if err := store.Save(channel.NodeState{Epoch: 1, ConfigRevision: "fixture-v1", AccessHash: hash, ApplyStatus: channel.StateApplied}); err != nil {
		return nil, err
	}
	pub, _, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		return nil, err
	}
	agent, err := channel.NewAgent(channel.AgentConfig{NodeID: n.id, Store: store, RecoveryPub: pub, MaxSkew: 2 * time.Minute,
		Handlers: map[string]channel.Handler{"apply_access_delta": func(command channel.Command, state *channel.NodeState) error {
			var payload struct {
				Grant      int
				Generation int
			}
			if err := json.Unmarshal(command.Payload, &payload); err != nil {
				return err
			}
			if payload.Grant < 0 || payload.Grant >= cfg.Grants {
				return errors.New("invalid test grant")
			}
			file, err := os.OpenFile(filepath.Join(n.dir, "executions.log"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0600)
			if err != nil {
				return err
			}
			if _, err = file.WriteString(command.CommandID + "\n"); err == nil {
				err = file.Sync()
			}
			if closeErr := file.Close(); err == nil {
				err = closeErr
			}
			if err != nil {
				return err
			}
			grants[fmt.Sprintf("grant-%05d", index*cfg.Grants+payload.Grant)] = channel.PayloadChecksum(command.Payload)
			state.AccessStateVersion++
			state.AccessHash, err = channel.NormalizedAccessHash(grants)
			return err
		}}})
	if err != nil {
		return nil, err
	}
	httpClient := channel.ControlHTTPClient(cert, pool, "panel.test")
	httpClient.Transport.(*http.Transport).DialContext = n.sockets.dial
	n.client = &channel.NodeClient{BaseURL: baseURL, HTTP: httpClient, Agent: agent, NodeID: n.id, HeartbeatInterval: cfg.Heartbeat, HeartbeatTimeout: cfg.PeerTimeout, RequestTimeout: cfg.RequestTimeout}
	n.client.DropAck = func(ack channel.Ack) bool {
		if ack.State == channel.StateApplied && n.lost.CompareAndSwap(false, true) {
			n.sockets.closeAll()
			return true
		}
		return false
	}
	nodeCtx, cancel := context.WithCancel(ctx)
	n.cancel = cancel
	go func() {
		n.done <- n.client.Run(nodeCtx, channel.RunConfig{BackoffBase: 20 * time.Millisecond, BackoffMax: cfg.MaxBackoff, PollInterval: cfg.Heartbeat})
	}()
	return n, nil
}
func stopNodes(nodes []*node) {
	for _, n := range nodes {
		n.cancel()
		n.sockets.closeAll()
		n.client.Close()
	}
	for _, n := range nodes {
		<-n.done
	}
}

func run(ctx context.Context, cfg config, progress func(sample)) (result stats, resultErr error) {
	if cfg.Nodes < 1 || cfg.Nodes > 100 || cfg.Grants < 1 || cfg.Duration <= 0 || cfg.CommandEvery <= 0 || cfg.Heartbeat <= 0 || cfg.PeerTimeout <= 0 || cfg.RequestTimeout <= 0 {
		return result, errors.New("invalid test configuration")
	}
	if cfg.IdleAt < 0 || cfg.BlackholeAt < 0 || cfg.IdleFor < 0 || cfg.BlackholeFor < 0 || (cfg.IdleFor > 0 && cfg.IdleAt+cfg.IdleFor > cfg.Duration) || (cfg.BlackholeFor > 0 && cfg.BlackholeAt+cfg.BlackholeFor > cfg.Duration) {
		return result, errors.New("test phases exceed duration")
	}
	if err := os.MkdirAll(cfg.Directory, 0700); err != nil {
		return result, err
	}
	ca, err := channel.NewCA("Mimas soak test", time.Now())
	if err != nil {
		return result, err
	}
	registry := channel.NewRegistry(ca, time.Now, 2*time.Hour)
	panel := channel.NewPanel(channel.PanelConfig{Registry: registry, Epoch: 1, MaxQueue: 128, CommandTTL: cfg.Duration + time.Minute, HeartbeatTimeout: 3 * cfg.Heartbeat})
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		return result, err
	}
	cert, err := ca.IssueServer([]string{"panel.test"}, time.Now())
	if err != nil {
		listener.Close()
		return result, err
	}
	server := &http.Server{Handler: panel.Handler(), TLSConfig: channel.ServerTLS(ca, cert), ReadHeaderTimeout: 5 * time.Second, ErrorLog: log.New(io.Discard, "", 0)}
	go server.ServeTLS(channel.BoundControlListener(listener, 256), "", "")
	defer server.Close()
	proxy, err := newRelay(listener.Addr().String())
	if err != nil {
		return result, err
	}
	defer proxy.Close()
	nodeCtx, cancelNodes := context.WithCancel(ctx)
	defer cancelNodes()
	var nodes []*node
	defer func() { stopNodes(nodes) }()
	for i := 0; i < cfg.Nodes; i++ {
		n, err := newNode(nodeCtx, panel, registry, ca, "https://"+proxy.listener.Addr().String(), i, cfg)
		if err != nil {
			return result, err
		}
		nodes = append(nodes, n)
	}
	warmup := time.NewTimer(30 * time.Second)
	defer warmup.Stop()
	for {
		online := 0
		for _, n := range nodes {
			s, _ := panel.NodeStatus(n.id)
			if s.Online {
				online++
			}
		}
		if online == cfg.Nodes {
			break
		}
		select {
		case <-ctx.Done():
			return result, ctx.Err()
		case <-warmup.C:
			return result, errors.New("nodes did not become ready")
		case <-time.After(10 * time.Millisecond):
		}
	}
	started := time.Now()
	cpuStart := processCPU()
	result = stats{Nodes: cfg.Nodes, EmulatedGrants: cfg.Nodes * cfg.Grants, LogicalCPUs: runtime.NumCPU(), GoMaxProcs: runtime.GOMAXPROCS(0), HeartbeatMS: cfg.Heartbeat.Milliseconds(), CommandEveryMS: cfg.CommandEvery.Milliseconds(), BlackholeMS: cfg.BlackholeFor.Milliseconds(), IdleMS: cfg.IdleFor.Milliseconds(), GoVersion: runtime.Version(), Scope: "single-process channel only; loopback TCP relay; durable node journals; synthetic grant digests; no PostgreSQL/admin API/user traffic or real NAT migration"}
	result.SourceCommit, result.OS, result.Arch, result.HostMemoryBytes = os.Getenv("GITHUB_SHA"), runtime.GOOS, runtime.GOARCH, hostMemory()
	queued := map[string]pending{}
	var healthy, disrupted []float64
	nextWave, nextSample := time.Duration(0), time.Duration(0)
	recoveryStarted := false
	recovered := cfg.BlackholeFor == 0
	recovering := false
	wasBlackhole := false
	var blackholeConnectionsAtStart uint64
	ticker := time.NewTicker(10 * time.Millisecond)
	defer ticker.Stop()
	for {
		elapsed := time.Since(started)
		inBlackhole := cfg.BlackholeFor > 0 && elapsed >= cfg.BlackholeAt && elapsed < cfg.BlackholeAt+cfg.BlackholeFor
		proxy.blackhole.Store(inBlackhole)
		if inBlackhole && !wasBlackhole {
			for _, n := range nodes {
				blackholeConnectionsAtStart += n.sockets.opened.Load()
			}
		}
		if !inBlackhole && wasBlackhole {
			for _, n := range nodes {
				result.BlackholeNewConnections += n.sockets.opened.Load()
			}
			result.BlackholeNewConnections -= blackholeConnectionsAtStart
		}
		wasBlackhole = inBlackhole
		if cfg.BlackholeFor > 0 && elapsed >= cfg.BlackholeAt+cfg.BlackholeFor && !recoveryStarted {
			recoveryStarted = true
			recovering = true
		}
		online := 0
		for _, n := range nodes {
			s, _ := panel.NodeStatus(n.id)
			if s.Online {
				online++
			}
		}
		if cfg.Nodes-online > result.PeakOffline {
			result.PeakOffline = cfg.Nodes - online
		}
		if recovering && online == cfg.Nodes {
			recovering = false
			recovered = true
			result.RecoveryAllOnlineMS = float64((elapsed - cfg.BlackholeAt - cfg.BlackholeFor).Microseconds()) / 1000
		}
		inIdle := cfg.IdleFor > 0 && elapsed >= cfg.IdleAt && elapsed < cfg.IdleAt+cfg.IdleFor
		if elapsed < cfg.Duration && elapsed >= nextWave {
			nextWave += cfg.CommandEvery
			if !inIdle {
				for _, n := range nodes {
					payload, _ := json.Marshal(struct{ Grant, Generation int }{(result.Enqueued / cfg.Nodes) % cfg.Grants, result.Enqueued / cfg.Nodes})
					at := time.Now()
					id, err := panel.Enqueue(n.id, "apply_access_delta", payload)
					if err != nil {
						return result, errors.New("test queue admission failed")
					}
					s, _ := panel.NodeStatus(n.id)
					queued[id] = pending{at, inBlackhole || recovering || !s.Online}
					result.Enqueued++
					n.expected++
				}
			}
		}
		for id, pending := range queued {
			state := panel.CommandState(id)
			if state == channel.StateApplied {
				latency := float64(time.Since(pending.at).Microseconds()) / 1000
				if pending.disrupted {
					disrupted = append(disrupted, latency)
				} else {
					healthy = append(healthy, latency)
				}
				result.Applied++
				delete(queued, id)
			} else if state == channel.StateFailed || state == channel.StateRejected || state == channel.StateNeedsCheck {
				return result, errors.New("command failed during soak")
			}
		}
		if elapsed >= nextSample {
			nextSample += 5 * time.Second
			var memory runtime.MemStats
			runtime.ReadMemStats(&memory)
			rss := processRSS()
			if rss > result.PeakRSSBytes {
				result.PeakRSSBytes = rss
			}
			if memory.HeapAlloc > result.PeakHeapBytes {
				result.PeakHeapBytes = memory.HeapAlloc
			}
			if progress != nil {
				progress(sample{elapsed.Seconds(), result.Applied, len(queued), online, rss, memory.HeapAlloc})
			}
		}
		settled := elapsed >= cfg.Duration && len(queued) == 0 && online == cfg.Nodes
		if settled {
			for _, n := range nodes {
				s, _ := panel.NodeStatus(n.id)
				if s.AccessStateVersion != n.expected {
					settled = false
					break
				}
			}
		}
		if settled {
			break
		}
		if elapsed > cfg.Duration+time.Minute {
			return result, errors.New("commands did not drain after soak")
		}
		select {
		case <-ctx.Done():
			return result, ctx.Err()
		case <-ticker.C:
		}
	}
	result.DurationSeconds = time.Since(started).Seconds()
	result.ProcessCPUPercent = (processCPU() - cpuStart).Seconds() / result.DurationSeconds / float64(result.GoMaxProcs) * 100
	cancelNodes()
	stopNodes(nodes)
	savedNodes := nodes
	nodes = nil // avoid a second wait in deferred cleanup
	for _, n := range savedNodes {
		result.ConnectionsOpened += n.sockets.opened.Load()
		if n.lost.Load() {
			result.ForcedACKLoss++
		}
		health, _ := panel.NodeStatus(n.id)
		result.Heartbeats += health.Received
		state, err := (diskStore{n.dir}).Load()
		if err != nil {
			return result, err
		}
		if state.ConfigRevision != "fixture-v1" || health.AccessStateVersion != state.AccessStateVersion || health.AccessHash != state.AccessHash {
			return result, errors.New("final applied state and heartbeat disagree")
		}
		data, err := os.ReadFile(filepath.Join(n.dir, "executions.log"))
		if err != nil {
			return result, err
		}
		seen := map[string]bool{}
		for _, id := range strings.Fields(string(data)) {
			result.Executions++
			if !seen[id] {
				seen[id] = true
				result.Unique++
			}
		}
	}
	filepath.WalkDir(cfg.Directory, func(path string, entry os.DirEntry, err error) error {
		if err == nil && !entry.IsDir() {
			if info, e := entry.Info(); e == nil {
				result.StateBytes += uint64(info.Size())
			}
		}
		return nil
	})
	result.HealthyCommands, result.DisruptedCommands = len(healthy), len(disrupted)
	result.HealthyP50MS = quantile(healthy, .50)
	result.HealthyP95MS = quantile(healthy, .95)
	result.HealthyMaxMS = quantile(healthy, 1)
	result.DisruptedP95MS = quantile(disrupted, .95)
	if result.Applied != result.Enqueued || result.Executions != result.Applied || result.Unique != result.Applied || !recovered {
		return result, errors.New("soak delivery, recovery or idempotence invariant failed")
	}
	if cfg.BlackholeFor > 3*cfg.Heartbeat && result.PeakOffline != cfg.Nodes {
		return result, errors.New("blackhole did not make all nodes offline")
	}
	return result, nil
}
func quantile(values []float64, q float64) float64 {
	if len(values) == 0 {
		return 0
	}
	copyOf := append([]float64(nil), values...)
	sort.Float64s(copyOf)
	index := int(float64(len(copyOf))*q+0.999999) - 1
	if index < 0 {
		index = 0
	}
	if index >= len(copyOf) {
		index = len(copyOf) - 1
	}
	return copyOf[index]
}

func main() {
	var cfg config
	var output string
	flag.IntVar(&cfg.Nodes, "nodes", 50, "independent node identities")
	flag.IntVar(&cfg.Grants, "grants", 100, "synthetic grant digests per node")
	flag.DurationVar(&cfg.Duration, "duration", time.Hour, "steady experiment duration")
	flag.DurationVar(&cfg.CommandEvery, "command-every", 10*time.Second, "one command per node per wave")
	flag.DurationVar(&cfg.Heartbeat, "heartbeat", 10*time.Second, "heartbeat interval")
	flag.DurationVar(&cfg.PeerTimeout, "peer-timeout", 30*time.Second, "missing receipt timeout")
	flag.DurationVar(&cfg.RequestTimeout, "request-timeout", 10*time.Second, "finite exchange deadline")
	flag.DurationVar(&cfg.MaxBackoff, "max-backoff", 10*time.Second, "maximum reconnect jitter")
	flag.DurationVar(&cfg.IdleAt, "idle-at", 4*time.Minute, "begin command-free interval")
	flag.DurationVar(&cfg.IdleFor, "idle-for", 3*time.Minute, "command-free interval, heartbeats remain active")
	flag.DurationVar(&cfg.BlackholeAt, "blackhole-at", 12*time.Minute, "begin bidirectional relay blackhole")
	flag.DurationVar(&cfg.BlackholeFor, "blackhole-for", 2*time.Minute, "silently discard encrypted TCP traffic")
	flag.StringVar(&cfg.Directory, "dir", "", "private fresh state directory")
	flag.StringVar(&output, "out", "", "public aggregate result file")
	flag.Parse()
	if cfg.Directory == "" || output == "" {
		fmt.Fprintln(os.Stderr, "private --dir and aggregate --out are required")
		os.Exit(2)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	lastProgress := time.Time{}
	result, err := run(ctx, cfg, func(s sample) {
		if time.Since(lastProgress) >= time.Minute {
			json.NewEncoder(os.Stdout).Encode(s)
			lastProgress = time.Now()
		}
	})
	data, _ := json.MarshalIndent(struct {
		Stats   stats `json:"stats"`
		Success bool  `json:"success"`
	}{result, err == nil}, "", "  ")
	if writeErr := os.WriteFile(output, append(data, '\n'), 0600); writeErr != nil {
		fmt.Fprintln(os.Stderr, "aggregate output failed")
		os.Exit(1)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "channel soak failed; see aggregate counters")
		os.Exit(1)
	}
	json.NewEncoder(os.Stdout).Encode(result)
}
