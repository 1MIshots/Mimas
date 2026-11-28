package main

import (
	"context"
	"testing"
	"time"
)

func TestShortSoakIncludesBlackholeAndLostACK(t *testing.T) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	cfg := config{Nodes: 2, Grants: 3, Directory: t.TempDir(), Duration: 2 * time.Second, CommandEvery: 60 * time.Millisecond, Heartbeat: 20 * time.Millisecond, PeerTimeout: 120 * time.Millisecond, RequestTimeout: 100 * time.Millisecond, MaxBackoff: 30 * time.Millisecond, IdleAt: 200 * time.Millisecond, IdleFor: 100 * time.Millisecond, BlackholeAt: 500 * time.Millisecond, BlackholeFor: 500 * time.Millisecond}
	result, err := run(ctx, cfg, nil)
	if err != nil {
		t.Fatal(err)
	}
	if result.PeakOffline != 2 || result.ForcedACKLoss != 2 || result.ConnectionsOpened < 4 || result.BlackholeNewConnections == 0 || result.Applied != result.Executions || result.Executions != result.Unique || result.DisruptedCommands == 0 || result.HealthyCommands == 0 || result.Heartbeats < 4 {
		t.Fatalf("incomplete resilience experiment: %+v", result)
	}
}
