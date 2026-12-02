//go:build linux

package crypto

import (
	"os"
	"path/filepath"
	"strings"
	"syscall"
)

// systemd may expose the service UID through an ACL: stat then shows a
// group read bit (the ACL mask), even though no ordinary group can read it.
// Only root-managed, read-only system credential mounts qualify. An env
// variable alone never relaxes ordinary key-file permissions.
func systemdCredentialFile(path string, opened os.FileInfo) bool {
	directory := os.Getenv("CREDENTIALS_DIRECTORY")
	if !filepath.IsAbs(directory) {
		return false
	}
	directory, err := filepath.EvalSymlinks(directory)
	if err != nil {
		return false
	}
	if !strings.HasPrefix(directory, "/run/credentials/") {
		return false
	}
	actual, err := filepath.Abs(path)
	if err != nil {
		return false
	}
	actual, err = filepath.EvalSymlinks(actual)
	if err != nil || filepath.Dir(actual) != directory {
		return false
	}
	link, err := os.Lstat(path)
	if err != nil || !link.Mode().IsRegular() {
		return false
	}
	current, err := os.Stat(actual)
	if err != nil || !os.SameFile(opened, current) || current.Mode().Perm() != 0440 {
		return false
	}
	dir, err := os.Stat(directory)
	if err != nil || !dir.IsDir() || dir.Mode().Perm()&0227 != 0 {
		return false
	}
	fileStat, ok := current.Sys().(*syscall.Stat_t)
	if !ok || fileStat.Uid != 0 || fileStat.Gid != 0 {
		return false
	}
	dirStat, ok := dir.Sys().(*syscall.Stat_t)
	if !ok || dirStat.Uid != 0 || dirStat.Gid != 0 {
		return false
	}
	var fs syscall.Statfs_t
	if err := syscall.Statfs(directory, &fs); err != nil || fs.Flags&syscall.MS_RDONLY == 0 {
		return false
	}
	return true
}
