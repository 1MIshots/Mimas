package nodes

import (
	"errors"
	"testing"
)

// ADR-0014: a node starts at the panel's control epoch, reports its epoch in
// hello, and is served only at exactly the panel's epoch.

func TestANodeIsServedOnlyAtThePanelsEpoch(t *testing.T) {
	s, pool := fixture(t)
	n := node(t, s, "eu-1")
	cert := enroll(t, s, n.ID)
	if epoch, err := s.Epoch(testCtx(t)); err != nil || epoch != 1 {
		t.Fatalf("panel epoch: %d %v", epoch, err)
	}
	if got := count(t, pool, `SELECT control_epoch FROM mimas.nodes WHERE id = $1`, n.ID); got != 1 {
		t.Fatalf("an enrolled node starts at epoch %d", got)
	}
	if err := guarded(testCtx(t), pool, s.Guard(cert)); err != nil {
		t.Fatalf("same epoch: %v", err)
	}
	// The node reports a higher epoch: recorded, and every change refused.
	if panel, err := s.Hello(testCtx(t), cert, 2, "0.1.0", 1, nil); !errors.Is(err, ErrEpochAhead) || panel != 1 {
		t.Fatalf("report a higher epoch: %d %v", panel, err)
	}
	if err := guarded(testCtx(t), pool, s.Guard(cert)); !errors.Is(err, ErrEpochAhead) {
		t.Fatalf("a node ahead of the panel served: %v", err)
	}
	if err := s.HeartbeatAs(testCtx(t), s.Guard(cert), n.ID, "0.2.0", 1); !errors.Is(err, ErrEpochAhead) {
		t.Fatalf("heartbeat of a node ahead: %v", err)
	}
	// A lower epoch (the panel advanced, the node did not) is refused too.
	if _, err := pool.Exec(testCtx(t), `UPDATE mimas.control_epoch SET epoch = 3`); err != nil {
		t.Fatal(err)
	}
	if err := guarded(testCtx(t), pool, s.Guard(cert)); !errors.Is(err, ErrEpochBehind) {
		t.Fatalf("a node behind the panel served: %v", err)
	}
	if _, err := s.Hello(testCtx(t), cert, 3, "0.1.0", 1, nil); err != nil {
		t.Fatalf("report the panel's epoch: %v", err)
	}
	if err := guarded(testCtx(t), pool, s.Guard(cert)); err != nil {
		t.Fatalf("epochs agree again: %v", err)
	}
	if _, err := s.Hello(testCtx(t), cert, 0, "0.1.0", 1, nil); !errors.Is(err, ErrInvalid) {
		t.Fatalf("epoch 0: %v", err)
	}
	if _, err := s.Hello(testCtx(t), cert, 3, "", 1, nil); !errors.Is(err, ErrInvalid) {
		t.Fatalf("no agent version: %v", err)
	}
	// A revoked certificate cannot report an epoch.
	if err := s.RevokeCertificate(testCtx(t), n.ID); err != nil {
		t.Fatal(err)
	}
	if _, err := s.Hello(testCtx(t), cert, 3, "0.1.0", 1, nil); !errors.Is(err, ErrUnauthorized) {
		t.Fatalf("revoked certificate reports an epoch: %v", err)
	}
}
