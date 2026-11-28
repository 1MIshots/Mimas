package channel

import (
	"context"
	"encoding/json"
	"io"
	"time"
)

func hasCapability(capabilities []string, want string) bool {
	for _, capability := range capabilities {
		if capability == want {
			return true
		}
	}
	return false
}

func (c *NodeClient) requestTimeout() time.Duration {
	if c.RequestTimeout > 0 {
		return c.RequestTimeout
	}
	return 10 * time.Second
}
func (c *NodeClient) peerTimeout() time.Duration {
	if c.HeartbeatTimeout > 0 {
		return c.HeartbeatTimeout
	}
	return 3 * c.heartbeatInterval()
}

// One reader keeps transport receipts independent from a slow command handler.
// The server's matching in-flight window bounds the command buffer.
func (c *NodeClient) receiveStream(ctx context.Context, body io.Reader, version int) (<-chan Envelope, <-chan Envelope, <-chan error, <-chan struct{}) {
	commands := make(chan Envelope, streamCommandWindow)
	receipts := make(chan Envelope, 1)
	errorsOut := make(chan error, 1)
	done := make(chan struct{})
	go func() {
		defer close(done)
		decoder := json.NewDecoder(body)
		for {
			var env Envelope
			if err := decoder.Decode(&env); err != nil {
				errorsOut <- err
				return
			}
			if env.ProtocolVersion != version || env.NodeID != c.NodeID {
				errorsOut <- ErrIncompatible
				return
			}
			switch env.Type {
			case TypeHeartbeatReceipt:
				select {
				case receipts <- env:
				case <-ctx.Done():
					return
				}
			case TypeCommand, TypeEpochAdvance:
				select {
				case commands <- env:
				case <-ctx.Done():
					return
				}
			default:
				errorsOut <- ErrIncompatible
				return
			}
		}
	}()
	return commands, receipts, errorsOut, done
}

// Only the exact outstanding nonce from this stream's epoch proves the peer
// is responding. Timers use monotonic elapsed time, independent of NTP changes.
func (c *NodeClient) monitorPeer(ctx context.Context, cancel context.CancelCauseFunc, session negotiation, out chan<- Envelope, receipts <-chan Envelope) {
	timer := time.NewTimer(0)
	defer timer.Stop()
	var pending *Envelope
	reset := func(delay time.Duration) {
		if !timer.Stop() {
			select {
			case <-timer.C:
			default:
			}
		}
		timer.Reset(delay)
	}
	for {
		select {
		case <-ctx.Done():
			return
		case <-timer.C:
			if pending != nil {
				cancel(ErrPeerTimeout)
				return
			}
			heartbeat := c.heartbeat(session)
			pending = &heartbeat
			select {
			case out <- heartbeat:
			case <-ctx.Done():
				return
			}
			reset(c.peerTimeout())
		case receipt := <-receipts:
			if pending == nil || receipt.CorrelationID != pending.MessageID || receipt.ControlEpoch != pending.ControlEpoch {
				continue
			}
			pending = nil
			reset(c.heartbeatInterval())
		}
	}
}
