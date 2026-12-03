//go:build linux

package lease

import "syscall"

// maxSyncError is systemd's NTPSynchronized rule: the kernel's maximum error
// estimate (microseconds) below 16 s. The kernel grows the estimate while
// no time daemon disciplines the clock and caps it at 16 s. STA_UNSYNC is
// ignored, as in systemd: daemons may set it only to keep the kernel from
// writing the RTC.
const maxSyncError = 16_000_000

// kernelSynced reads, without changing anything, whether the kernel
// considers the wall clock synchronized.
func kernelSynced() (bool, error) {
	var tx syscall.Timex
	if _, err := syscall.Adjtimex(&tx); err != nil {
		return false, err
	}
	return int64(tx.Maxerror) < maxSyncError, nil
}
