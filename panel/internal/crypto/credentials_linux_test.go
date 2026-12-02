//go:build linux

package crypto

import (
	"os"
	"path/filepath"
	"testing"
)

func TestCredentialExceptionDoesNotAllowOrdinaryReadableFiles(t *testing.T) {
	for _, kind := range []string{"unset", "elsewhere", "relative", "world_file", "writable_file", "group_directory", "world_directory", "outside_symlink", "inside_symlink", "foreign_owner"} {
		t.Run(kind, func(t *testing.T) {
			dir := t.TempDir()
			path := filepath.Join(dir, "kek")
			t.Setenv("CREDENTIALS_DIRECTORY", dir)
			if err := InitKeyFile(path); err != nil {
				t.Fatal(err)
			}
			if err := os.Chmod(path, 0440); err != nil {
				t.Fatal(err)
			}
			switch kind {
			case "unset":
				t.Setenv("CREDENTIALS_DIRECTORY", "")
			case "elsewhere":
				t.Setenv("CREDENTIALS_DIRECTORY", t.TempDir())
			case "relative":
				t.Setenv("CREDENTIALS_DIRECTORY", ".")
			case "world_file":
				if err := os.Chmod(path, 0444); err != nil {
					t.Fatal(err)
				}
			case "writable_file":
				if err := os.Chmod(path, 0640); err != nil {
					t.Fatal(err)
				}
			case "group_directory":
				if err := os.Chmod(dir, 0750); err != nil {
					t.Fatal(err)
				}
			case "world_directory":
				if err := os.Chmod(dir, 0701); err != nil {
					t.Fatal(err)
				}
			case "outside_symlink":
				link := filepath.Join(t.TempDir(), "link")
				if err := os.Symlink(path, link); err != nil {
					t.Fatal(err)
				}
				path = link
			case "inside_symlink":
				link := filepath.Join(dir, "link")
				if err := os.Symlink(path, link); err != nil {
					t.Fatal(err)
				}
				path = link
			case "foreign_owner":
				if os.Geteuid() != 0 {
					t.Skip("root-only ownership case, exercised in root credential run")
				}
				if err := os.Chown(path, 65534, 65534); err != nil {
					t.Fatal(err)
				}
			}
			if _, err := LoadKeyFile(path); err == nil {
				t.Fatal("unprotected file accepted as systemd credential")
			}
		})
	}
}
