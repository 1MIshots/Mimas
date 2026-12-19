package backup

import (
	"os"
	"syscall"
)

func openDeliveryFile(root *os.Root, name string) (*os.File, error) {
	// Root.OpenFile may resolve symlinks inside the root. Open the one
	// basename directly relative to the pinned directory instead. A FIFO
	// substituted for the checked file must not block before f.Stat.
	dir, err := root.Open(".")
	if err != nil {
		return nil, err
	}
	defer dir.Close()
	for {
		fd, err := syscall.Openat(int(dir.Fd()), name,
			syscall.O_RDONLY|syscall.O_CLOEXEC|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
		if err == syscall.EINTR {
			continue
		}
		if err != nil {
			return nil, err
		}
		return os.NewFile(uintptr(fd), name), nil
	}
}
