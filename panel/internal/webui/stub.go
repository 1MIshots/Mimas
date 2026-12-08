//go:build !webui

package webui

import (
	"embed"
	"io/fs"
)

// The stub page: Go builds and tests need no Node (ADR-0022 п. 6, В11-а).
//
//go:embed stub
var stub embed.FS

var files, _ = fs.Sub(stub, "stub")

const built = false
