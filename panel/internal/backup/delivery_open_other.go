//go:build !linux

package backup

import "os"

func openDeliveryFile(root *os.Root, name string) (*os.File, error) {
	// The panel server runs on Linux. Non-Linux test/CLI callers still check
	// Lstat and the opened descriptor against the recorded publication.
	return root.Open(name)
}
