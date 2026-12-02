//go:build !linux

package crypto

import "os"

func systemdCredentialFile(string, os.FileInfo) bool { return false }
