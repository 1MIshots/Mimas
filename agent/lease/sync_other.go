//go:build !linux

package lease

import "errors"

// The agent runs on Linux only; elsewhere the clock is never trusted.
func kernelSynced() (bool, error) {
	return false, errors.New("lease: clock synchronization is read only on Linux")
}
