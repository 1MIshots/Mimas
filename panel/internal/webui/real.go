//go:build webui

package webui

import (
	"embed"
	"io/fs"
)

// The real UI: web/check.sh runs `npm run build`, which writes dist/ here,
// then builds the panel with -tags webui (ADR-0022 п. 6). dist/ is not in
// the repository.
//
//go:embed all:dist
var dist embed.FS

var files, _ = fs.Sub(dist, "dist")

const built = true
