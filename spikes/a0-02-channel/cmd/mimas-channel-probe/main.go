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
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	channel "github.com/1mishots/mimas/spikes/a0-02-channel"
)

type bootstrap struct {
	Token       string `json:"token"`
	CAPin       string `json:"ca_pin"`
	RecoveryPub []byte `json:"recovery_pub"`
	ServerName  string `json:"server_name"`
	BlackholeMS int64  `json:"blackhole_ms,omitempty"`
}
type report struct {
	HTTP2                   bool   `json:"http2"`
	Applied                 int    `json:"applied"`
	Executions              int    `json:"executions"`
	Unique                  int    `json:"unique"`
	JournalSurvived         bool   `json:"journal_survived"`
	Polling                 bool   `json:"polling"`
	TCPDrops                int    `json:"tcp_drops"`
	NoCertRejected          bool   `json:"no_cert_rejected"`
	SpoofRejected           bool   `json:"spoof_rejected"`
	DurationMS              int64  `json:"duration_ms"`
	Heartbeats              uint64 `json:"heartbeats"`
	HeartbeatState          bool   `json:"heartbeat_state"`
	TimeReliable            bool   `json:"time_reliable"`
	Connections             int    `json:"connections"`
	HoldMS                  int64  `json:"hold_ms,omitempty"`
	BlackholeMS             int64  `json:"blackhole_ms,omitempty"`
	TransientStatusFailures int    `json:"transient_status_failures,omitempty"`
	BlackholeRecovered      bool   `json:"blackhole_recovered,omitempty"`
}

const nodeID = "probe-node"

type status struct {
	Total, Applied, PollRequests int
	Heartbeats                   uint64
	HeartbeatStateVersion        uint64
	HeartbeatHash                string
	Online, TimeReliable         bool
}
type diskStore struct{ directory string }

func (d diskStore) Load() (channel.NodeState, error) {
	data, err := os.ReadFile(filepath.Join(d.directory, "journal.json"))
	if os.IsNotExist(err) {
		return channel.NodeState{Epoch: 1}, nil
	}
	if err != nil {
		return channel.NodeState{}, err
	}
	var state channel.NodeState
	err = json.Unmarshal(data, &state)
	return state, err
}
func (d diskStore) Save(state channel.NodeState) error {
	data, err := json.Marshal(state)
	if err != nil {
		return err
	}
	f, err := os.CreateTemp(d.directory, ".journal-")
	if err != nil {
		return err
	}
	defer os.Remove(f.Name())
	if _, err = f.Write(data); err == nil {
		err = f.Sync()
	}
	if closeErr := f.Close(); err == nil {
		err = closeErr
	}
	if err != nil {
		return err
	}
	return os.Rename(f.Name(), filepath.Join(d.directory, "journal.json"))
}

func startPanel(listener net.Listener, directory string) (*http.Server, bootstrap, error) {
	return startNamedPanel(listener, directory, "panel.test")
}

func startNamedPanel(listener net.Listener, directory, serverName string) (*http.Server, bootstrap, error) {
	if serverName == "" {
		return nil, bootstrap{}, errors.New("TLS server name is required")
	}
	if err := os.MkdirAll(directory, 0700); err != nil {
		return nil, bootstrap{}, err
	}
	ca, err := channel.NewCA("Mimas A0 network probe", time.Now())
	if err != nil {
		return nil, bootstrap{}, err
	}
	registry := channel.NewRegistry(ca, time.Now, 10*time.Minute)
	if err := registry.CreateNode(nodeID); err != nil {
		return nil, bootstrap{}, err
	}
	token, err := registry.IssueToken(nodeID, 3*time.Minute)
	if err != nil {
		return nil, bootstrap{}, err
	}
	pub, _, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		return nil, bootstrap{}, err
	}
	boot := bootstrap{Token: token, CAPin: ca.Fingerprint(), RecoveryPub: pub, ServerName: serverName}
	encoded, _ := json.Marshal(boot)
	if err := os.WriteFile(filepath.Join(directory, "bootstrap.json"), encoded, 0600); err != nil {
		return nil, bootstrap{}, err
	}
	panel := channel.NewPanel(channel.PanelConfig{Registry: registry, Epoch: 1, MaxQueue: 128, CommandTTL: 3 * time.Minute})
	var mu sync.Mutex
	var ids []string
	var polls atomic.Int32
	enqueue := func(n int) error {
		for i := 0; i < n; i++ {
			id, err := panel.Enqueue(nodeID, "apply_access_delta", json.RawMessage(`{"probe":true}`))
			if err != nil {
				return err
			}
			ids = append(ids, id)
		}
		return nil
	}
	if err := enqueue(40); err != nil {
		return nil, bootstrap{}, err
	}
	current := func() status {
		mu.Lock()
		defer mu.Unlock()
		s := status{Total: len(ids), PollRequests: int(polls.Load())}
		for _, id := range ids {
			if panel.CommandState(id) == channel.StateApplied {
				s.Applied++
			}
		}
		health, _ := panel.NodeStatus(nodeID)
		s.Heartbeats, s.HeartbeatStateVersion, s.HeartbeatHash = health.Received, health.AccessStateVersion, health.AccessHash
		s.Online, s.TimeReliable = health.Online, health.TimeReliable
		return s
	}
	auth := func(next http.HandlerFunc) http.HandlerFunc {
		return func(w http.ResponseWriter, r *http.Request) {
			if r.TLS == nil || len(r.TLS.VerifiedChains) == 0 {
				http.Error(w, "certificate required", 401)
				return
			}
			id, err := registry.Authorize(r.TLS.VerifiedChains[0][0])
			if err != nil || id != nodeID {
				http.Error(w, "identity refused", 403)
				return
			}
			next(w, r)
		}
	}
	mux := http.NewServeMux()
	control := panel.Handler()
	mux.Handle("/v1/", control)
	mux.Handle("/blocked/", http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == "/blocked/v1/stream" {
			http.Error(w, "probe stream unavailable", 505)
			return
		}
		if r.URL.Path == "/blocked/v1/poll" {
			polls.Add(1)
		}
		http.StripPrefix("/blocked", control).ServeHTTP(w, r)
	}))
	mux.HandleFunc("GET /probe/status", auth(func(w http.ResponseWriter, r *http.Request) { json.NewEncoder(w).Encode(current()) }))
	mux.HandleFunc("POST /probe/next", auth(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		defer mu.Unlock()
		if len(ids) == 40 {
			for _, id := range ids {
				if panel.CommandState(id) != channel.StateApplied {
					http.Error(w, "first phase incomplete", 409)
					return
				}
			}
			if enqueue(20) != nil {
				http.Error(w, "enqueue failed", 500)
				return
			}
		}
		w.WriteHeader(204)
	}))
	cert, err := ca.IssueServer([]string{serverName}, time.Now())
	if err != nil {
		return nil, bootstrap{}, err
	}
	server := &http.Server{Handler: mux, TLSConfig: channel.ServerTLS(ca, cert), ReadHeaderTimeout: 5 * time.Second, IdleTimeout: 30 * time.Second, ErrorLog: log.New(io.Discard, "", 0)}
	go server.ServeTLS(channel.BoundControlListener(listener, 256), "", "")
	return server, boot, nil
}

func fetchStatus(ctx context.Context, client *http.Client, baseURL string) (status, bool, error) {
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	req, err := http.NewRequestWithContext(ctx, "GET", baseURL+"/probe/status", nil)
	if err != nil {
		return status{}, false, errors.New("bad probe URL")
	}
	resp, err := client.Do(req)
	if err != nil {
		return status{}, false, errors.New("status request failed")
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return status{}, false, errors.New("status identity refused")
	}
	var s status
	if json.NewDecoder(io.LimitReader(resp.Body, 1<<20)).Decode(&s) != nil {
		return s, false, errors.New("status decode failed")
	}
	return s, resp.ProtoMajor == 2, nil
}

func runNode(ctx context.Context, baseURL string, boot bootstrap, directory string) (report, error) {
	return runBoundNode(ctx, baseURL, boot, directory, nil)
}

func runBoundNode(ctx context.Context, baseURL string, boot bootstrap, directory string, sourceIP net.IP) (report, error) {
	return runHoldingNode(ctx, baseURL, boot, directory, sourceIP, 0)
}

func runHoldingNode(ctx context.Context, baseURL string, boot bootstrap, directory string, sourceIP net.IP, hold time.Duration) (report, error) {
	started := time.Now()
	var result report
	result.HoldMS, result.BlackholeMS = hold.Milliseconds(), boot.BlackholeMS
	baseURL = strings.TrimRight(baseURL, "/")
	if err := os.MkdirAll(directory, 0700); err != nil {
		return result, errors.New("node directory failed")
	}
	serverName := boot.ServerName
	if serverName == "" {
		serverName = "panel.test"
	}
	dialer := &net.Dialer{Timeout: 10 * time.Second}
	if sourceIP != nil {
		dialer.LocalAddr = &net.TCPAddr{IP: sourceIP}
	}
	cert, pool, err := channel.EnrollNodeWithDialer(ctx, baseURL, serverName, boot.Token, boot.CAPin, dialer)
	if err != nil {
		return result, fmt.Errorf("enrollment failed (%s)", enrollmentCause(err))
	}
	client := channel.ControlHTTPClient(cert, pool, serverName)
	transport := client.Transport.(*http.Transport)
	defer transport.CloseIdleConnections()
	var connectionMu sync.Mutex
	var connections []net.Conn
	transport.DialContext = func(ctx context.Context, network, address string) (net.Conn, error) {
		connection, err := dialer.DialContext(ctx, network, address)
		if err == nil {
			connectionMu.Lock()
			connections = append(connections, connection)
			connectionMu.Unlock()
		}
		return connection, err
	}
	// A client without a certificate cannot query even the probe's own state.
	bare := transport.Clone()
	bare.TLSClientConfig = bare.TLSClientConfig.Clone()
	bare.TLSClientConfig.Certificates = nil
	defer bare.CloseIdleConnections()
	req, _ := http.NewRequestWithContext(ctx, "GET", baseURL+"/probe/status", nil)
	response, err := (&http.Client{Transport: bare}).Do(req)
	if err != nil {
		return result, errors.New("unauthenticated request probe failed")
	}
	response.Body.Close()
	if response.StatusCode != 401 {
		return result, errors.New("missing certificate was accepted")
	}
	result.NoCertRejected = true
	store := diskStore{directory: directory}
	newAgent := func() (*channel.Agent, error) {
		return channel.NewAgent(channel.AgentConfig{NodeID: nodeID, Store: store, RecoveryPub: boot.RecoveryPub, MaxSkew: 2 * time.Minute,
			Handlers: map[string]channel.Handler{"apply_access_delta": func(c channel.Command, state *channel.NodeState) error {
				f, err := os.OpenFile(filepath.Join(directory, "executions.log"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0600)
				if err != nil {
					return err
				}
				_, err = f.WriteString(c.CommandID + "\n")
				if err == nil {
					err = f.Sync()
				}
				if closeErr := f.Close(); err == nil {
					err = closeErr
				}
				if err != nil {
					return err
				}
				state.AccessStateVersion++
				state.AccessHash, err = channel.NormalizedAccessHash(map[string]string{"probe-access": channel.PayloadChecksum(c.Payload)})
				if err != nil {
					return err
				}
				return nil
			}}})
	}
	agent, err := newAgent()
	if err != nil {
		return result, errors.New("agent initialization failed")
	}
	node := &channel.NodeClient{BaseURL: baseURL, HTTP: client, Agent: agent, NodeID: "forged-node", HeartbeatInterval: 50 * time.Millisecond}
	defer node.Close()
	if hold > 0 {
		node.HeartbeatInterval = time.Second
		node.HeartbeatTimeout = 3 * time.Second
		node.RequestTimeout = 2 * time.Second
	}
	if _, err := node.PollOnce(ctx, nil); !errors.Is(err, channel.ErrUnauthorized) {
		return result, errors.New("spoofed node identity was accepted")
	}
	result.SpoofRejected = true
	node.NodeID = nodeID
	// Close the actual TCP socket after applying command 1 and before its ACK.
	transport.CloseIdleConnections()
	node.DropAck = func(channel.Ack) bool {
		connectionMu.Lock()
		defer connectionMu.Unlock()
		for _, connection := range connections {
			connection.Close()
		}
		result.TCPDrops++
		return true
	}
	if err := node.Stream(ctx); err == nil || ctx.Err() != nil || result.TCPDrops != 1 {
		return result, errors.New("TCP-loss phase did not reach applied-before-ACK")
	}
	persisted, err := store.Load()
	if err != nil || persisted.LastSeq != 1 || persisted.AccessStateVersion != 1 {
		return result, errors.New("command journal was not persisted before ACK loss")
	}
	s, _, err := fetchStatus(ctx, client, baseURL)
	if err != nil || s.Applied != 0 {
		return result, errors.New("lost ACK was reported as success")
	}
	agent, err = newAgent()
	if err != nil {
		return result, errors.New("journal reopen failed")
	}
	result.JournalSurvived = true
	node.Agent = agent
	node.DropAck = nil
	connectionsBeforeHold := 0
	finishPhase := func(target int, polling bool) error {
		phaseStarted := time.Now()
		phase, cancel := context.WithCancel(ctx)
		defer cancel()
		done := make(chan error, 1)
		go func() {
			done <- node.Run(phase, channel.RunConfig{BackoffBase: 10 * time.Millisecond, BackoffMax: 100 * time.Millisecond, PollInterval: 30 * time.Millisecond})
		}()
		defer func() { cancel(); <-done }()
		for {
			s, h2, err := fetchStatus(phase, client, baseURL)
			if err != nil {
				if hold > 0 && err.Error() == "status request failed" {
					result.TransientStatusFailures++
					select {
					case <-ctx.Done():
						return errors.New("delivery phase timed out")
					case <-time.After(250 * time.Millisecond):
					}
					continue
				}
				return err
			}
			result.HTTP2 = result.HTTP2 || h2
			if s.Applied == target && s.Heartbeats >= 2 && s.HeartbeatStateVersion == uint64(target) && s.HeartbeatHash == agent.State().AccessHash {
				if polling && s.PollRequests == 0 {
					return errors.New("fallback did not use polling")
				}
				if !s.Online || !s.TimeReliable {
					return errors.New("heartbeat liveness or clock check failed")
				}
				result.Heartbeats, result.HeartbeatState, result.TimeReliable = s.Heartbeats, true, s.TimeReliable
				if !polling && hold > 0 {
					if connectionsBeforeHold == 0 {
						connectionMu.Lock()
						connectionsBeforeHold = len(connections)
						connectionMu.Unlock()
					}
					if time.Since(phaseStarted) < hold {
						select {
						case <-ctx.Done():
							return errors.New("held stream timed out")
						case <-time.After(50 * time.Millisecond):
						}
						continue
					}
				}
				return nil
			}
			select {
			case <-ctx.Done():
				return errors.New("delivery phase timed out")
			case <-time.After(50 * time.Millisecond):
			}
		}
	}
	if err := finishPhase(40, false); err != nil {
		return result, err
	}
	req, _ = http.NewRequestWithContext(ctx, "POST", baseURL+"/probe/next", nil)
	response, err = client.Do(req)
	if err != nil {
		return result, errors.New("second phase request failed")
	}
	response.Body.Close()
	if response.StatusCode != 204 {
		return result, errors.New("second phase rejected")
	}
	node.BaseURL = baseURL + "/blocked"
	if err := finishPhase(60, true); err != nil {
		return result, err
	}
	result.Polling = true
	state, err := store.Load()
	if err != nil || state.LastSeq != 60 || state.AccessStateVersion != 60 {
		return result, errors.New("final journal state incorrect")
	}
	data, err := os.ReadFile(filepath.Join(directory, "executions.log"))
	if err != nil {
		return result, errors.New("execution evidence missing")
	}
	unique := map[string]bool{}
	for _, id := range strings.Fields(string(data)) {
		result.Executions++
		unique[id] = true
	}
	result.Unique = len(unique)
	result.Applied = 60
	result.DurationMS = time.Since(started).Milliseconds()
	connectionMu.Lock()
	result.Connections = len(connections)
	connectionMu.Unlock()
	result.BlackholeRecovered = boot.BlackholeMS > 0 && result.TransientStatusFailures > 0 && result.Connections > connectionsBeforeHold
	if boot.BlackholeMS > 0 && !result.BlackholeRecovered {
		return result, errors.New("scheduled blackhole recovery not observed")
	}
	if result.Executions != 60 || result.Unique != 60 || !result.HTTP2 {
		return result, errors.New("duplicate execution or HTTP/2 failure")
	}
	return result, nil
}

func main() {
	mode := flag.String("mode", "", "panel or node")
	listen := flag.String("listen", "127.0.0.1:24484", "test listen address")
	directory := flag.String("dir", "", "private test directory")
	baseURL := flag.String("url", "", "HTTPS panel URL")
	bootstrapPath := flag.String("bootstrap", "", "private bootstrap file")
	serverName := flag.String("server-name", "panel.test", "TLS name placed in the private bootstrap")
	sourceAddress := flag.String("source-ip", "", "optional local source address for this probe only")
	blackholeAfter := flag.Duration("blackhole-after", 0, "panel only: begin raw TLS blackhole after this delay")
	blackholeFor := flag.Duration("blackhole-for", 0, "panel only: blackhole duration")
	holdFirst := flag.Duration("hold-first", 0, "node only: keep first streaming phase alive")
	flag.Parse()
	if *directory == "" {
		fmt.Fprintln(os.Stderr, "private --dir is required")
		os.Exit(2)
	}
	if *blackholeAfter < 0 || *blackholeFor < 0 || *holdFirst < 0 || *blackholeAfter+*blackholeFor > 150*time.Second || *holdFirst > 150*time.Second {
		fmt.Fprintln(os.Stderr, "test timing must fit the three-minute bootstrap lifetime")
		os.Exit(2)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	ctx, cancel := context.WithTimeout(ctx, 3*time.Minute)
	defer cancel()
	var err error
	if *mode == "panel" {
		var listener net.Listener
		listener, err = net.Listen("tcp", *listen)
		if err == nil {
			var server *http.Server
			if *blackholeFor > 0 {
				listener = &gatedListener{Listener: listener, started: time.Now(), after: *blackholeAfter, forDuration: *blackholeFor}
			}
			var boot bootstrap
			server, boot, err = startNamedPanel(listener, *directory, *serverName)
			if err == nil && *blackholeFor > 0 {
				boot.BlackholeMS = blackholeFor.Milliseconds()
				data, _ := json.Marshal(boot)
				err = os.WriteFile(filepath.Join(*directory, "bootstrap.json"), data, 0600)
				if err != nil {
					server.Close()
				}
			}
			if err == nil {
				fmt.Println("ready")
				<-ctx.Done()
				server.Close()
			} else {
				listener.Close()
			}
		}
	} else if *mode == "node" {
		var data []byte
		data, err = os.ReadFile(*bootstrapPath)
		var boot bootstrap
		if err == nil {
			err = json.Unmarshal(data, &boot)
		}
		if err == nil {
			var result report
			var sourceIP net.IP
			if *sourceAddress != "" {
				sourceIP = net.ParseIP(*sourceAddress)
				if sourceIP == nil {
					err = errors.New("invalid local source address")
				}
			}
			if err == nil {
				result, err = runHoldingNode(ctx, *baseURL, boot, *directory, sourceIP, *holdFirst)
			}
			if err == nil {
				json.NewEncoder(os.Stdout).Encode(result)
			}
		}
	} else {
		err = errors.New("mode must be panel or node")
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "probe failed:", safeError(err))
		os.Exit(1)
	}
}

func safeError(err error) string {
	// Infrastructure errors may contain addresses; only internal stage labels
	// (no URL, token or certificate data) are useful in the public result.
	message := err.Error()
	if strings.ContainsAny(message, "/:@") {
		return "infrastructure stage failed"
	}
	return message
}

func enrollmentCause(err error) string {
	for errors.Unwrap(err) != nil {
		err = errors.Unwrap(err)
	}
	message := strings.ToLower(err.Error())
	for _, pair := range [][2]string{{"status 403", "token refused"}, {"status 400", "request refused"}, {"timeout", "network timeout"}, {"deadline", "network deadline"}, {"refused", "connection refused"}, {"reset", "connection reset"}, {"pinned", "CA pin refused"}, {"certificate", "certificate verification refused"}, {"eof", "connection ended"}} {
		if strings.Contains(message, pair[0]) {
			return pair[1]
		}
	}
	return fmt.Sprintf("cause type %T", err)
}
