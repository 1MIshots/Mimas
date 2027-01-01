//go:build !linux

package backup

import "os"

const queueBackendSupported = false

func openQueueLedger(*os.Root) (*os.File, error)   { return nil, ErrQueueConfiguration }
func lockDeliveryQueue(*os.Root) (*os.File, error) { return nil, ErrQueueConfiguration }
