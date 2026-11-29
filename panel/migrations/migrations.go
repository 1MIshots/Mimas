// Package migrations embeds the panel's SQL migrations (ADR-0002: goose v3,
// files in panel/migrations, embedded in the binary).
package migrations

import "embed"

// FS holds the migration files at its root.
//
//go:embed *.sql
var FS embed.FS
