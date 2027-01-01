package backup

import (
	"errors"
	"io"
	"os"
	"path/filepath"
	"syscall"
	"testing"
	"time"
)

func TestOpenDeliveryFileDoesNotFollowSymlinksOrWaitForFIFOWriter(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "ciphertext.age"), []byte("synthetic ciphertext"), 0600); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink("ciphertext.age", filepath.Join(dir, "link.age")); err != nil {
		t.Fatal(err)
	}
	if err := syscall.Mkfifo(filepath.Join(dir, "fifo.age"), 0600); err != nil {
		t.Fatal(err)
	}
	root, err := os.OpenRoot(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer root.Close()
	if f, err := openDeliveryFile(root, "link.age"); err == nil {
		f.Close()
		t.Fatal("the descriptor opener followed a symlink within the root")
	}

	// An O_RDWR descriptor allows a blocking O_RDONLY open to return
	// too; F_GETFL then makes the nonblocking contract testable without
	// introducing sleeps or a hanging mutant.
	fd, err := syscall.Open(filepath.Join(dir, "fifo.age"), syscall.O_RDWR|syscall.O_NONBLOCK|syscall.O_CLOEXEC, 0)
	if err != nil {
		t.Fatal(err)
	}
	defer syscall.Close(fd)
	f, err := openDeliveryFile(root, "fifo.age")
	if err != nil {
		t.Fatal(err)
	}
	defer f.Close()
	// Fd can clear O_NONBLOCK on a pollable os.File. Check inside
	// SyscallConn.Control to inspect the open file description unchanged.
	raw, err := f.SyscallConn()
	if err != nil {
		t.Fatal(err)
	}
	var flags uintptr
	var errno syscall.Errno
	if err := raw.Control(func(fd uintptr) {
		flags, _, errno = syscall.Syscall(syscall.SYS_FCNTL, fd, syscall.F_GETFL, 0)
	}); err != nil {
		t.Fatal(err)
	}
	if errno != 0 || flags&syscall.O_NONBLOCK == 0 {
		t.Fatalf("the descriptor opener did not open the FIFO nonblocking: %v", errno)
	}
}

func TestPrepareDeliveryDoesNotChangeAnAmbiguousLocalOutputPath(t *testing.T) {
	dir := t.TempDir()
	canonical := filepath.Join(dir, "copy.age")
	invalid := []string{canonical + "/", dir + "/missing/../copy.age"}
	write := func(w io.Writer) error {
		_, err := io.WriteString(w, "synthetic ciphertext")
		return err
	}
	for _, path := range invalid {
		if _, err := publish(t.Context(), path, write); !errors.Is(err, ErrFile) {
			t.Fatalf("invalid local output created a file: %v", err)
		}
		if _, err := os.Lstat(canonical); !os.IsNotExist(err) {
			t.Fatal("local output was silently rewritten to a clean path")
		}
	}

	sub := filepath.Join(dir, "actual", "sub")
	if err := os.MkdirAll(sub, 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.Symlink(sub, filepath.Join(dir, "alias")); err != nil {
		t.Fatal(err)
	}
	operatorPath := dir + "/alias/../copy.age"
	published, err := publish(t.Context(), operatorPath, write)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(filepath.Join(dir, "actual", "copy.age")); err != nil {
		t.Fatal("the local copy did not use the operator's path")
	}
	// Even identical bytes at the lexically clean path do not make it the
	// original generation.
	if err := os.WriteFile(canonical, []byte("synthetic ciphertext"), 0600); err != nil {
		t.Fatal(err)
	}
	now := time.Now()
	r := Result{Path: operatorPath, SHA256: published.sha256,
		delivery: bindDeliveryPublication(operatorPath, generationName(now), now, published)}
	if _, err := r.PrepareDelivery(t.Context()); !errors.Is(err, ErrDeliverySource) {
		t.Fatalf("delivery silently substituted a different file: %v", err)
	}
}
