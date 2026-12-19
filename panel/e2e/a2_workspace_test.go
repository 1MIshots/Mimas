package e2e

import (
	"os"
	"path/filepath"
	"runtime"
	"testing"
)

// This regression does not require PostgreSQL, pg_dump, a running panel or SSH.
// It checks the exact output-path helper used by runA2 against the publisher's
// owner-only directory requirement, even under an ordinary 0755 workspace.
func TestA2ArchiveUsesAPrivateOutputDirectory(t *testing.T) {
	for _, mode := range []os.FileMode{0755, 0700} {
		t.Run(mode.String(), func(t *testing.T) {
			workspace := t.TempDir()
			if runtime.GOOS != "windows" {
				if err := os.Chmod(workspace, mode); err != nil {
					t.Fatal(err)
				}
			}
			archive := drillArchivePath(t, workspace)
			directory := filepath.Dir(archive)
			if directory == workspace || filepath.Dir(directory) != workspace || filepath.Base(archive) != "copy.age" {
				t.Fatal("archive was not placed in a dedicated workspace child")
			}
			info, err := os.Lstat(directory)
			if err != nil || !info.IsDir() {
				t.Fatalf("archive directory: %v", err)
			}
			if runtime.GOOS != "windows" && info.Mode().Perm() != 0700 {
				t.Fatalf("archive directory mode = %04o, want 0700", info.Mode().Perm())
			}
			if _, err := os.Lstat(archive); !os.IsNotExist(err) {
				t.Fatalf("path preparation must not create an archive: %v", err)
			}
		})
	}
}
