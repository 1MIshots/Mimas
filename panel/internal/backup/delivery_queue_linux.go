package backup

import (
	"errors"
	"os"
	"syscall"
)

const queueBackendSupported = true

// Open relative to the pinned private directory without following a final
// symlink or blocking on a FIFO substituted for a queue file.
func openQueueFile(root *os.Root, name string, flags int) (*os.File, error) {
	dir, err := root.Open(".")
	if err != nil {
		return nil, err
	}
	defer dir.Close()
	for {
		fd, err := syscall.Openat(int(dir.Fd()), name, flags|syscall.O_CLOEXEC|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0600)
		if err == syscall.EINTR {
			continue
		}
		if err != nil {
			return nil, err
		}
		return os.NewFile(uintptr(fd), name), nil
	}
}
func openQueueLedger(root *os.Root) (*os.File, error) {
	return openQueueFile(root, queueLedgerName, syscall.O_RDONLY)
}
func lockDeliveryQueue(root *os.Root) (*os.File, error) {
	file, err := openQueueFile(root, queueLockName, syscall.O_RDWR|syscall.O_CREAT)
	if err != nil {
		return nil, ErrQueueStore
	}
	info, err := file.Stat()
	if err != nil || !info.Mode().IsRegular() || info.Mode().Perm()&0077 != 0 {
		file.Close()
		return nil, ErrQueueStore
	}
	for {
		err = syscall.Flock(int(file.Fd()), syscall.LOCK_EX|syscall.LOCK_NB)
		if err == syscall.EINTR {
			continue
		}
		break
	}
	if err != nil {
		file.Close()
		if errors.Is(err, syscall.EWOULDBLOCK) || errors.Is(err, syscall.EAGAIN) {
			return nil, ErrQueueBusy
		}
		return nil, ErrQueueStore
	}
	return file, nil
}
