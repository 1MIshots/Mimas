// A0 two-host experiment. Only the dedicated Panel listener can blackhole
// traffic; the host network configuration is never changed.
package main

import (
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
	"net/url"
	"os"
	"os/signal"
	"path/filepath"
	"runtime"
	"sort"
	"strings"
	"sync/atomic"
	"syscall"
	"time"

	channel "github.com/1mishots/mimas/spikes/a0-02-channel"
)

type entry struct{ ID, Token string }
type bootstrap struct {
	CAPin, ServerName                            string
	RecoveryPub                                  []byte
	Nodes                                        []entry
	Grants                                       int
	HeartbeatMS, PeerTimeoutMS, RequestTimeoutMS int64
}
type config struct {
	Nodes, Grants                                                          int
	Duration, Every, Heartbeat, PeerTimeout, RequestTimeout, CutAt, CutFor time.Duration
	Directory, ServerName                                                  string
}
type aggregate struct {
	Final, Success                                                    bool
	Nodes, Grants, Enqueued, Applied, PeakOffline                     int
	HealthyP95MS, DisruptedP95MS, RecoveryAllOnlineMS, ElapsedSeconds float64
	HealthyCommands, DisruptedCommands                                int
	Heartbeats                                                        uint64
	GoVersion, Arch, Scope                                            string
}
type clientResult struct {
	Nodes, Grants, Executions, Unique, ForcedACKLoss int
	DurationMS                                       int64
	FinalStateMatches                                bool
	GoVersion, Arch                                  string
}
type waiting struct {
	at        time.Time
	disrupted bool
}

func initialGrants(id string, n int) map[string]string {
	grants := make(map[string]string, n)
	for i := 0; i < n; i++ {
		grants[fmt.Sprintf("%s/grant-%03d", id, i)] = channel.PayloadChecksum([]byte(fmt.Sprintf("synthetic-grant-%d", i)))
	}
	return grants
}

type delta struct{ Grant, Generation int }

func applyDigest(grants map[string]string, id string, payload []byte, n int) error {
	var d delta
	if json.Unmarshal(payload, &d) != nil || d.Grant < 0 || d.Grant >= n {
		return errors.New("invalid test delta")
	}
	grants[fmt.Sprintf("%s/grant-%03d", id, d.Grant)] = channel.PayloadChecksum(payload)
	return nil
}

type fileStore struct{ dir string }

func (s fileStore) Load() (channel.NodeState, error) {
	var state channel.NodeState
	data, err := os.ReadFile(filepath.Join(s.dir, "journal.json"))
	if err != nil {
		return state, err
	}
	err = json.Unmarshal(data, &state)
	return state, err
}
func (s fileStore) Save(state channel.NodeState) error {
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
	if e := file.Close(); err == nil {
		err = e
	}
	if err != nil {
		return err
	}
	return os.Rename(file.Name(), filepath.Join(s.dir, "journal.json"))
}

type cutListener struct {
	net.Listener
	active atomic.Bool
}

func (l *cutListener) Accept() (net.Conn, error) {
	connection, err := l.Listener.Accept()
	if err != nil {
		return nil, err
	}
	return &cutConn{Conn: connection, active: &l.active}, nil
}

type cutConn struct {
	net.Conn
	active *atomic.Bool
}

func (c *cutConn) Read(buffer []byte) (int, error) {
	for {
		n, err := c.Conn.Read(buffer)
		if n > 0 && c.active.Load() {
			if err != nil {
				return 0, err
			}
			continue
		}
		return n, err
	}
}
func (c *cutConn) Write(buffer []byte) (int, error) {
	if c.active.Load() {
		return len(buffer), nil
	}
	return c.Conn.Write(buffer)
}

func runPanel(ctx context.Context, listener net.Listener, cfg config, progress func(aggregate)) (aggregate, error) {
	var result aggregate
	if cfg.Nodes < 1 || cfg.Nodes > 50 || cfg.Grants < 1 || cfg.Every <= 0 || cfg.Duration <= 0 || cfg.CutAt < 0 || cfg.CutFor < 0 || cfg.CutAt+cfg.CutFor > cfg.Duration {
		return result, errors.New("invalid test configuration")
	}
	if err := os.MkdirAll(cfg.Directory, 0700); err != nil {
		return result, err
	}
	ca, err := channel.NewCA("Mimas WAN A0", time.Now())
	if err != nil {
		return result, err
	}
	registry := channel.NewRegistry(ca, time.Now, 30*time.Minute)
	panel := channel.NewPanel(channel.PanelConfig{Registry: registry, Epoch: 1, MaxQueue: 128, CommandTTL: cfg.Duration + time.Minute, HeartbeatTimeout: 3 * cfg.Heartbeat})
	recovery, _, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		return result, err
	}
	boot := bootstrap{CAPin: ca.Fingerprint(), ServerName: cfg.ServerName, RecoveryPub: recovery, Grants: cfg.Grants, HeartbeatMS: cfg.Heartbeat.Milliseconds(), PeerTimeoutMS: cfg.PeerTimeout.Milliseconds(), RequestTimeoutMS: cfg.RequestTimeout.Milliseconds()}
	desired := make([]map[string]string, cfg.Nodes)
	versions := make([]uint64, cfg.Nodes)
	for i := 0; i < cfg.Nodes; i++ {
		id := fmt.Sprintf("wan-%03d", i)
		if err := registry.CreateNode(id); err != nil {
			return result, err
		}
		token, err := registry.IssueToken(id, 10*time.Minute)
		if err != nil {
			return result, err
		}
		boot.Nodes = append(boot.Nodes, entry{id, token})
		desired[i] = initialGrants(id, cfg.Grants)
	}
	data, _ := json.Marshal(boot)
	if err := os.WriteFile(filepath.Join(cfg.Directory, "bootstrap.json"), data, 0600); err != nil {
		return result, err
	}
	var published atomic.Pointer[aggregate]
	done := make(chan struct{}, 1)
	auth := func(next http.HandlerFunc) http.HandlerFunc {
		return func(w http.ResponseWriter, r *http.Request) {
			if r.TLS == nil || len(r.TLS.VerifiedChains) == 0 {
				http.Error(w, "certificate required", 401)
				return
			}
			id, err := registry.Authorize(r.TLS.VerifiedChains[0][0])
			if err != nil || id != boot.Nodes[0].ID {
				http.Error(w, "controller identity required", 403)
				return
			}
			next(w, r)
		}
	}
	mux := http.NewServeMux()
	mux.Handle("/v1/", panel.Handler())
	mux.HandleFunc("GET /probe/progress", auth(func(w http.ResponseWriter, r *http.Request) {
		state := published.Load()
		if state == nil {
			json.NewEncoder(w).Encode(aggregate{Nodes: cfg.Nodes, Scope: "warming"})
			return
		}
		json.NewEncoder(w).Encode(state)
	}))
	mux.HandleFunc("POST /probe/done", auth(func(w http.ResponseWriter, r *http.Request) {
		select {
		case done <- struct{}{}:
		default:
		}
		w.WriteHeader(204)
	}))
	certificate, err := ca.IssueServer([]string{cfg.ServerName}, time.Now())
	if err != nil {
		return result, err
	}
	gate := &cutListener{Listener: channel.BoundControlListener(listener, 256)}
	server := &http.Server{Handler: mux, TLSConfig: channel.ServerTLS(ca, certificate), ReadHeaderTimeout: 5 * time.Second, ErrorLog: log.New(io.Discard, "", 0)}
	go server.ServeTLS(gate, "", "")
	defer server.Close()
	started := time.Time{}
	nextWave, nextPublish := time.Duration(0), time.Duration(0)
	queued := map[string]waiting{}
	var healthy, disrupted []float64
	recovering, recovered := false, cfg.CutFor == 0
	result = aggregate{Nodes: cfg.Nodes, Grants: cfg.Nodes * cfg.Grants, GoVersion: runtime.Version(), Arch: runtime.GOARCH, Scope: "two hosts; independent mTLS nodes; synthetic grant digests; test-listener blackhole; no host route/firewall changes or actual NAT migration"}
	ticker := time.NewTicker(10 * time.Millisecond)
	defer ticker.Stop()
	for {
		online := 0
		for _, node := range boot.Nodes {
			s, _ := panel.NodeStatus(node.ID)
			if s.Online {
				online++
			}
		}
		if started.IsZero() {
			if online == cfg.Nodes {
				started = time.Now()
			}
			select {
			case <-ctx.Done():
				return result, ctx.Err()
			case <-ticker.C:
			}
			continue
		}
		elapsed := time.Since(started)
		result.ElapsedSeconds = elapsed.Seconds()
		broken := cfg.CutFor > 0 && elapsed >= cfg.CutAt && elapsed < cfg.CutAt+cfg.CutFor
		gate.active.Store(broken)
		if cfg.CutFor > 0 && elapsed >= cfg.CutAt+cfg.CutFor && !recovered {
			recovering = true
			if online == cfg.Nodes {
				result.RecoveryAllOnlineMS = float64((elapsed - cfg.CutAt - cfg.CutFor).Microseconds()) / 1000
				recovered = true
				recovering = false
			}
		}
		if cfg.Nodes-online > result.PeakOffline {
			result.PeakOffline = cfg.Nodes - online
		}
		if elapsed < cfg.Duration && elapsed >= nextWave {
			nextWave += cfg.Every
			for i, node := range boot.Nodes {
				payload, _ := json.Marshal(delta{int(versions[i]) % cfg.Grants, int(versions[i])})
				at := time.Now()
				id, err := panel.Enqueue(node.ID, "apply_access_delta", payload)
				if err != nil {
					return result, errors.New("test queue failed")
				}
				if err := applyDigest(desired[i], node.ID, payload, cfg.Grants); err != nil {
					return result, err
				}
				versions[i]++
				queued[id] = waiting{at, broken || recovering || online < cfg.Nodes}
				result.Enqueued++
			}
		}
		for id, pending := range queued {
			state := panel.CommandState(id)
			if state == channel.StateApplied {
				ms := float64(time.Since(pending.at).Microseconds()) / 1000
				if pending.disrupted {
					disrupted = append(disrupted, ms)
				} else {
					healthy = append(healthy, ms)
				}
				result.Applied++
				delete(queued, id)
			} else if state == channel.StateFailed || state == channel.StateRejected || state == channel.StateNeedsCheck {
				return result, errors.New("test command failed")
			}
		}
		settled := elapsed >= cfg.Duration && len(queued) == 0 && online == cfg.Nodes && recovered
		if settled {
			for i, node := range boot.Nodes {
				state, _ := panel.NodeStatus(node.ID)
				hash, _ := channel.NormalizedAccessHash(desired[i])
				if state.AccessStateVersion != versions[i] || state.AccessHash != hash || state.ConfigRevision != "wan-fixture" {
					settled = false
					break
				}
			}
		}
		if elapsed >= nextPublish || settled {
			nextPublish += time.Second
			result.Heartbeats = 0
			for _, node := range boot.Nodes {
				s, _ := panel.NodeStatus(node.ID)
				result.Heartbeats += s.Received
			}
			copyOf := result
			published.Store(&copyOf)
			if progress != nil {
				progress(copyOf)
			}
		}
		if settled {
			result.Final, result.Success = true, true
			result.HealthyP95MS = quantile(healthy, .95)
			result.DisruptedP95MS = quantile(disrupted, .95)
			result.HealthyCommands, result.DisruptedCommands = len(healthy), len(disrupted)
			copyOf := result
			published.Store(&copyOf)
			break
		}
		if elapsed > cfg.Duration+time.Minute {
			return result, errors.New("two-host state did not settle")
		}
		select {
		case <-ctx.Done():
			return result, ctx.Err()
		case <-ticker.C:
		}
	}
	select {
	case <-done:
		// Let the final 204 reach the client before closing its connection.
		shutdownCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		return result, server.Shutdown(shutdownCtx)
	case <-ctx.Done():
		return result, ctx.Err()
	case <-time.After(20 * time.Second):
		return result, errors.New("client did not acknowledge final evidence")
	}
}

type clientNode struct {
	client *channel.NodeClient
	dir    string
	done   chan error
	lost   atomic.Bool
}

func runClients(ctx context.Context, baseURL string, boot bootstrap, directory string, source net.IP) (clientResult, error) {
	var result clientResult
	started := time.Now()
	ctx, cancel := context.WithCancel(ctx)
	defer cancel()
	var nodes []*clientNode
	stop := func() {
		cancel()
		for _, node := range nodes {
			node.client.Close()
		}
		for _, node := range nodes {
			<-node.done
		}
	}
	defer func() {
		if nodes != nil {
			stop()
		}
	}()
	for _, entry := range boot.Nodes {
		dir := filepath.Join(directory, entry.ID)
		if err := os.MkdirAll(dir, 0700); err != nil {
			return result, err
		}
		if _, err := os.Stat(filepath.Join(dir, "journal.json")); !os.IsNotExist(err) {
			return result, errors.New("fresh client directory required")
		}
		dialer := &net.Dialer{Timeout: 10 * time.Second}
		if source != nil {
			dialer.LocalAddr = &net.TCPAddr{IP: source}
		}
		certificate, roots, err := channel.EnrollNodeWithDialer(ctx, baseURL, boot.ServerName, entry.Token, boot.CAPin, dialer)
		if err != nil {
			return result, fmt.Errorf("two-host enrollment failed: %s", privateNetworkError(err))
		}
		grants := initialGrants(entry.ID, boot.Grants)
		hash, _ := channel.NormalizedAccessHash(grants)
		store := fileStore{dir}
		if err := store.Save(channel.NodeState{Epoch: 1, ConfigRevision: "wan-fixture", AccessHash: hash, ApplyStatus: channel.StateApplied}); err != nil {
			return result, err
		}
		node := &clientNode{dir: dir, done: make(chan error, 1)}
		agent, err := channel.NewAgent(channel.AgentConfig{NodeID: entry.ID, Store: store, RecoveryPub: boot.RecoveryPub, MaxSkew: 2 * time.Minute, Handlers: map[string]channel.Handler{"apply_access_delta": func(command channel.Command, state *channel.NodeState) error {
			file, err := os.OpenFile(filepath.Join(dir, "executions.log"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0600)
			if err != nil {
				return err
			}
			if _, err = file.WriteString(command.CommandID + "\n"); err == nil {
				err = file.Sync()
			}
			if e := file.Close(); err == nil {
				err = e
			}
			if err != nil {
				return err
			}
			if err := applyDigest(grants, entry.ID, command.Payload, boot.Grants); err != nil {
				return err
			}
			state.AccessStateVersion++
			state.AccessHash, err = channel.NormalizedAccessHash(grants)
			return err
		}}})
		if err != nil {
			return result, err
		}
		httpClient := channel.ControlHTTPClient(certificate, roots, boot.ServerName)
		httpClient.Transport.(*http.Transport).DialContext = dialer.DialContext
		node.client = &channel.NodeClient{BaseURL: baseURL, HTTP: httpClient, Agent: agent, NodeID: entry.ID, HeartbeatInterval: time.Duration(boot.HeartbeatMS) * time.Millisecond, HeartbeatTimeout: time.Duration(boot.PeerTimeoutMS) * time.Millisecond, RequestTimeout: time.Duration(boot.RequestTimeoutMS) * time.Millisecond}
		node.client.DropAck = func(ack channel.Ack) bool {
			if ack.State == channel.StateApplied && node.lost.CompareAndSwap(false, true) {
				node.client.Close()
				return true
			}
			return false
		}
		nodes = append(nodes, node)
		go func() {
			node.done <- node.client.Run(ctx, channel.RunConfig{BackoffBase: 100 * time.Millisecond, BackoffMax: time.Second, PollInterval: time.Second})
		}()
	}
	if len(nodes) == 0 {
		return result, errors.New("empty node bundle")
	}
	controller := nodes[0].client.HTTP
	var final aggregate
	for {
		requestCtx, requestCancel := context.WithTimeout(ctx, 5*time.Second)
		request, _ := http.NewRequestWithContext(requestCtx, "GET", baseURL+"/probe/progress", nil)
		response, err := controller.Do(request)
		if err == nil {
			if response.StatusCode == 200 {
				err = json.NewDecoder(io.LimitReader(response.Body, 1<<20)).Decode(&final)
			} else {
				err = errors.New("controller refused")
			}
			response.Body.Close()
		}
		requestCancel()
		if err == nil && final.Final {
			if !final.Success {
				return result, errors.New("server did not validate final state")
			}
			break
		}
		select {
		case <-ctx.Done():
			return result, ctx.Err()
		case <-time.After(time.Second):
		}
	}
	stop()
	completedNodes := nodes
	nodes = nil // Cleanup also runs on evidence/acknowledgement errors below.
	for _, node := range completedNodes {
		state, err := (fileStore{node.dir}).Load()
		if err != nil {
			return result, err
		}
		if state.ConfigRevision != "wan-fixture" {
			return result, errors.New("client revision changed")
		}
		data, err := os.ReadFile(filepath.Join(node.dir, "executions.log"))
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
		if int(state.AccessStateVersion) != len(seen) {
			return result, errors.New("journal and execution evidence disagree")
		}
		if node.lost.Load() {
			result.ForcedACKLoss++
		}
	}
	result.Nodes, result.Grants, result.DurationMS, result.FinalStateMatches, result.GoVersion, result.Arch = len(completedNodes), len(completedNodes)*boot.Grants, time.Since(started).Milliseconds(), true, runtime.Version(), runtime.GOARCH
	if result.Executions != final.Applied || result.Unique != final.Applied {
		return result, errors.New("client execution invariant failed")
	}
	requestCtx, requestCancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer requestCancel()
	request, _ := http.NewRequestWithContext(requestCtx, "POST", baseURL+"/probe/done", nil)
	response, err := controller.Do(request)
	if err != nil {
		return result, errors.New("final evidence acknowledgement failed")
	}
	response.Body.Close()
	if response.StatusCode != 204 {
		return result, errors.New("final evidence acknowledgement refused")
	}
	return result, nil
}

// Strip request URLs and socket endpoints before reporting a network cause.
func privateNetworkError(err error) string {
	var requestError *url.Error
	if errors.As(err, &requestError) {
		err = requestError.Err
	}
	var operationError *net.OpError
	if errors.As(err, &operationError) {
		err = operationError.Err
	}
	var dnsError *net.DNSError
	if errors.As(err, &dnsError) {
		return "DNS resolution failed"
	}
	return err.Error()
}

func quantile(values []float64, q float64) float64 {
	if len(values) == 0 {
		return 0
	}
	copyOf := append([]float64(nil), values...)
	sort.Float64s(copyOf)
	index := int(float64(len(copyOf))*q+.999999) - 1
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
	var mode, listen, baseURL, bootPath, output, sourceAddress string
	flag.StringVar(&mode, "mode", "", "panel or nodes")
	flag.StringVar(&listen, "listen", "127.0.0.1:0", "test Panel address")
	flag.StringVar(&baseURL, "url", "", "private HTTPS target URL")
	flag.StringVar(&cfg.ServerName, "server-name", "panel.test", "TLS SAN/SNI")
	flag.StringVar(&cfg.Directory, "dir", "", "private fresh state directory")
	flag.StringVar(&bootPath, "bootstrap", "", "private node bundle")
	flag.StringVar(&output, "out", "", "aggregate evidence path")
	flag.StringVar(&sourceAddress, "source-ip", "", "local source for these test nodes only")
	flag.IntVar(&cfg.Nodes, "nodes", 50, "node identities")
	flag.IntVar(&cfg.Grants, "grants", 100, "synthetic grant digests per node")
	flag.DurationVar(&cfg.Duration, "duration", 10*time.Minute, "after every node is ready")
	flag.DurationVar(&cfg.Every, "command-every", 10*time.Second, "one command per node per wave")
	flag.DurationVar(&cfg.Heartbeat, "heartbeat", 5*time.Second, "heartbeat interval")
	flag.DurationVar(&cfg.PeerTimeout, "peer-timeout", 15*time.Second, "receipt deadline")
	flag.DurationVar(&cfg.RequestTimeout, "request-timeout", 5*time.Second, "finite HTTP deadline")
	flag.DurationVar(&cfg.CutAt, "blackhole-at", 3*time.Minute, "blackhole after readiness")
	flag.DurationVar(&cfg.CutFor, "blackhole-for", time.Minute, "drop TLS bytes without host network changes")
	flag.Parse()
	if cfg.Directory == "" || output == "" {
		fmt.Fprintln(os.Stderr, "private --dir and aggregate --out required")
		os.Exit(2)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	ctx, cancel := context.WithTimeout(ctx, cfg.Duration+3*time.Minute)
	defer cancel()
	var result any
	var err error
	if mode == "panel" {
		var listener net.Listener
		listener, err = net.Listen("tcp", listen)
		if err == nil {
			last := time.Time{}
			result, err = runPanel(ctx, listener, cfg, func(state aggregate) {
				if time.Since(last) >= time.Minute {
					json.NewEncoder(os.Stdout).Encode(state)
					last = time.Now()
				}
			})
		}
	} else if mode == "nodes" {
		var data []byte
		data, err = os.ReadFile(bootPath)
		var boot bootstrap
		if err == nil {
			err = json.Unmarshal(data, &boot)
		}
		source := net.ParseIP(sourceAddress)
		if sourceAddress != "" && source == nil {
			err = errors.New("invalid local source")
		}
		if err == nil {
			result, err = runClients(ctx, baseURL, boot, cfg.Directory, source)
		}
	} else {
		err = errors.New("invalid mode")
	}
	data, _ := json.MarshalIndent(struct {
		Success bool `json:"success"`
		Result  any  `json:"result"`
	}{err == nil, result}, "", "  ")
	if writeErr := os.WriteFile(output, append(data, '\n'), 0600); writeErr != nil {
		fmt.Fprintln(os.Stderr, "aggregate write failed")
		os.Exit(1)
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "WAN experiment failed:", err)
		os.Exit(1)
	}
	json.NewEncoder(os.Stdout).Encode(result)
}
