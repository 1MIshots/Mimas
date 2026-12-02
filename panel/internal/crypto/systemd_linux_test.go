//go:build linux

package crypto

import (
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"syscall"
	"testing"
)

// Re-exec the test binary inside a real system unit; no key bytes leave
// the credential file. The environment contains only the directory path.
func TestSystemdCredentialProbe(t *testing.T) {
	if os.Getenv("MIMAS_CREDENTIAL_PROBE") != "1" {
		t.Skip("systemd child probe")
	}
	path := filepath.Join(os.Getenv("CREDENTIALS_DIRECTORY"), "kek")
	info, err := os.Stat(path)
	if err != nil {
		t.Fatal(err)
	}
	t.Logf("credential mode %04o; euid %d", info.Mode().Perm(), os.Geteuid())
	if _, err := LoadKeyFile(path); err != nil {
		t.Fatal(err)
	}
}

func TestSystemdCredentialLookalikesAreRefused(t *testing.T) {
	if os.Getenv("MIMAS_TEST_SYSTEMD_CREDENTIALS") != "1" {
		t.Skip("root mount checks are opt-in")
	}
	if os.Geteuid() != 0 {
		t.Fatal("credential mount checks require root")
	}
	for _, kind := range []string{"writable_mount", "world_file", "world_directory", "file_owner", "file_group", "directory_owner", "directory_group", "symlink", "outside_directory"} {
		t.Run(kind, func(t *testing.T) {
			source := t.TempDir()
			target, err := os.MkdirTemp("/run/credentials", "mimas-lookalike-")
			if err != nil {
				t.Fatal(err)
			}
			if kind == "outside_directory" {
				if err := os.Remove(target); err != nil {
					t.Fatal(err)
				}
				target = t.TempDir()
			}
			mounted := false
			t.Cleanup(func() {
				if mounted {
					_ = syscall.Unmount(target, 0)
				}
				_ = os.RemoveAll(target)
			})
			file := filepath.Join(source, "kek")
			if err := InitKeyFile(file); err != nil {
				t.Fatal(err)
			}
			if err := os.Chmod(file, 0440); err != nil {
				t.Fatal(err)
			}
			if err := os.Chmod(source, 0550); err != nil {
				t.Fatal(err)
			}
			switch kind {
			case "world_file":
				if err := os.Chmod(file, 0444); err != nil {
					t.Fatal(err)
				}
			case "world_directory":
				if err := os.Chmod(source, 0551); err != nil {
					t.Fatal(err)
				}
			case "file_owner":
				if err := os.Chown(file, 65534, 0); err != nil {
					t.Fatal(err)
				}
			case "file_group":
				if err := os.Chown(file, 0, 65534); err != nil {
					t.Fatal(err)
				}
			case "directory_owner":
				if err := os.Chown(source, 65534, 0); err != nil {
					t.Fatal(err)
				}
			case "directory_group":
				if err := os.Chown(source, 0, 65534); err != nil {
					t.Fatal(err)
				}
			case "symlink":
				if err := os.Rename(file, file+".original"); err != nil {
					t.Fatal(err)
				}
				if err := os.Symlink(filepath.Base(file)+".original", file); err != nil {
					t.Fatal(err)
				}
			}
			if err := syscall.Mount(source, target, "", syscall.MS_BIND, ""); err != nil {
				t.Fatal(err)
			}
			mounted = true
			if kind != "writable_mount" {
				if err := syscall.Mount("", target, "", syscall.MS_BIND|syscall.MS_REMOUNT|syscall.MS_RDONLY, ""); err != nil {
					t.Fatal(err)
				}
			}
			t.Setenv("CREDENTIALS_DIRECTORY", target)
			if _, err := LoadKeyFile(filepath.Join(target, "kek")); err == nil {
				t.Fatal("unprotected credential lookalike accepted")
			}
		})
	}
}

// Explicit opt-in: root and systemd needed. Ordinary CI keeps the portable
// negative tests; the review run sets this variable and requires success.
func TestRealSystemdLoadCredential(t *testing.T) {
	if os.Getenv("MIMAS_TEST_SYSTEMD_CREDENTIALS") != "1" {
		t.Skip("set MIMAS_TEST_SYSTEMD_CREDENTIALS=1 as root with systemd")
	}
	if os.Geteuid() != 0 {
		t.Fatal("systemd integration requires root")
	}
	dir, err := os.MkdirTemp("/tmp", "mimas-systemd-credential-")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.RemoveAll(dir) })
	if err := os.Chmod(dir, 0755); err != nil {
		t.Fatal(err)
	}
	exe, err := os.Executable()
	if err != nil {
		t.Fatal(err)
	}
	src, err := os.Open(exe)
	if err != nil {
		t.Fatal(err)
	}
	defer src.Close()
	probe := filepath.Join(dir, "probe.test")
	dst, err := os.OpenFile(probe, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0555)
	if err != nil {
		t.Fatal(err)
	}
	_, err = io.Copy(dst, src)
	closeErr := dst.Close()
	if err != nil {
		t.Fatal(err)
	}
	if closeErr != nil {
		t.Fatal(closeErr)
	}
	file := filepath.Join(dir, "source-kek")
	if err := InitKeyFile(file); err != nil {
		t.Fatal(err)
	}
	users := []string{"root"}
	if user := os.Getenv("MIMAS_TEST_SYSTEMD_USER"); user != "" {
		users = append(users, user)
	}
	for i, user := range users {
		t.Run(user, func(t *testing.T) {
			unit := fmt.Sprintf("mimas-credential-test-%d-%d", os.Getpid(), i)
			cmd := exec.Command("systemd-run", "--quiet", "--wait", "--collect", "--pipe", "--unit="+unit, "-p", "User="+user, "-p", "LoadCredential=kek:"+file, "--setenv=MIMAS_CREDENTIAL_PROBE=1", probe, "-test.run=^TestSystemdCredentialProbe$", "-test.v")
			out, err := cmd.CombinedOutput()
			t.Logf("%s", out)
			if err != nil {
				t.Fatal(err)
			}
		})
	}
}
