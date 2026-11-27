package main

import (
	"context"
	"net"
	"testing"
	"time"
)

func TestProbeSurvivesTCPDropWithDurableJournalAndPollingFallback(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	server, boot, err := startPanel(listener, t.TempDir())
	if err != nil {
		listener.Close()
		t.Fatal(err)
	}
	defer server.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	result, err := runNode(ctx, "https://"+listener.Addr().String(), boot, t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	if !result.HTTP2 || !result.JournalSurvived || !result.Polling || result.TCPDrops != 1 || result.Applied != 60 || result.Executions != 60 || result.Unique != 60 {
		t.Fatalf("transport lost safety or delivery: %+v", result)
	}
}

func TestProbeUsesConfiguredTLSName(t *testing.T) {
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	server, boot, err := startNamedPanel(listener, t.TempDir(), "control.example.net")
	if err != nil {
		listener.Close()
		t.Fatal(err)
	}
	defer server.Close()
	if boot.ServerName != "control.example.net" {
		t.Fatal("requested TLS name was not included in bootstrap")
	}
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	if _, err := runNode(ctx, "https://"+listener.Addr().String(), boot, t.TempDir()); err != nil {
		t.Fatal(err)
	}
}
