//go:build !linux

package backup

import (
	"errors"
	"testing"
	"time"
)

func TestDeliveryQueueUnsupportedBackendFailsClosed(t *testing.T) {
	q, err := OpenDeliveryQueue(t.TempDir(), QueuePolicy{MaxAttempts: 3, BaseDelay: time.Minute, MaxDelay: time.Hour})
	if q != nil {
		_ = q.Close()
		t.Fatal("unsupported backend returned a live queue")
	}
	if !errors.Is(err, ErrQueueConfiguration) {
		t.Fatalf("unsupported backend: %v", err)
	}
}
