package main

import (
	"context"
	"encoding/json"
	"net"
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestTwoHostHarnessShortRun(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	cfg := config{Nodes: 2, Grants: 3, Duration: 2 * time.Second, Every: 100 * time.Millisecond, Heartbeat: 20 * time.Millisecond, PeerTimeout: 120 * time.Millisecond, RequestTimeout: 100 * time.Millisecond, CutAt: 500 * time.Millisecond, CutFor: 500 * time.Millisecond, Directory: t.TempDir(), ServerName: "panel.test"}
	panelDone := make(chan error, 1)
	go func() { _, err := runPanel(ctx, listener, cfg, nil); panelDone <- err }()
	var boot bootstrap
	for i := 0; i < 100; i++ {
		data, err := os.ReadFile(filepath.Join(cfg.Directory, "bootstrap.json"))
		if err == nil && json.Unmarshal(data, &boot) == nil {
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	result, err := runClients(ctx, "https://"+listener.Addr().String(), boot, t.TempDir(), nil)
	if err != nil {
		t.Fatal(err)
	}
	if err := <-panelDone; err != nil {
		t.Fatal(err)
	}
	if result.Nodes != 2 || result.ForcedACKLoss != 2 || result.Executions != result.Unique || !result.FinalStateMatches {
		t.Fatal("incomplete two-host experiment")
	}
}
