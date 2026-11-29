package channel

import (
	"context"
	"net"
	"strings"
	"testing"
	"time"
)

func TestEnrollmentUsesProvidedDialerAndKeepsTokenOnBindFailure(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	if err := h.reg.CreateNode("source-bind"); err != nil {
		t.Fatal(err)
	}
	token, err := h.reg.IssueToken("source-bind", time.Minute)
	if err != nil {
		t.Fatal(err)
	}
	// A negative local port must fail before connecting on every platform.
	dialer := &net.Dialer{Timeout: time.Second, LocalAddr: &net.TCPAddr{IP: net.ParseIP("127.0.0.1"), Port: -1}}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	if _, _, err := EnrollNodeWithDialer(ctx, h.url, "panel.test", token, h.ca.Fingerprint(), dialer); err == nil {
		t.Fatal("explicit source binding was ignored")
	}
	// The failed local bind must not consume the server's one-time token.
	if _, _, err := EnrollNode(ctx, h.url, "panel.test", token, h.ca.Fingerprint()); err != nil {
		t.Fatal(err)
	}
}

func TestBoundEnrollmentStillChecksPinBeforeSendingToken(t *testing.T) {
	h := newHarness(t, PanelConfig{})
	if err := h.reg.CreateNode("bound-pin"); err != nil {
		t.Fatal(err)
	}
	token, err := h.reg.IssueToken("bound-pin", time.Minute)
	if err != nil {
		t.Fatal(err)
	}
	dialer := &net.Dialer{Timeout: time.Second, LocalAddr: &net.TCPAddr{IP: net.ParseIP("127.0.0.1")}}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	if _, _, err := EnrollNodeWithDialer(ctx, h.url, "panel.test", token, strings.Repeat("0", 64), dialer); err == nil {
		t.Fatal("source binding disabled CA pinning")
	}
	if _, _, err := EnrollNodeWithDialer(ctx, h.url, "panel.test", token, h.ca.Fingerprint(), dialer); err != nil {
		t.Fatal("failed pin verification consumed enrollment token")
	}
}
