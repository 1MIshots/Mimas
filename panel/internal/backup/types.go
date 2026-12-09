// Package backup creates and verifies encrypted operator backups and rehearses
// their restoration in a disposable database (ADR-0002/0003).
package backup

import (
	"errors"
	"io"
	"time"
)

const (
	// FormatVersion 2 adds restore_id (ADR-0024 п. 2); format 1 is refused.
	FormatVersion = 2
	DatabasePart  = "database.dump"
	KEKPart       = "kek.bin"
	CAKeyPart     = "panel-ca.key"
	CACertPart    = "panel-ca.crt"
	ManifestPart  = "manifest.json"
)

var (
	ErrRecipients = errors.New("backup needs at least two distinct X25519 public recipient keys")
	ErrArchive    = errors.New("backup archive is incomplete, damaged or unsupported")
)

// Part supplies a known-size stream. Its bytes and any key material must
// never be placed in diagnostics. Open is called once; the writer closes it.
type Part struct {
	Name string
	Size int64
	Open func() (io.ReadCloser, error)
}

type PartDigest struct {
	Name   string `json:"name"`
	Size   int64  `json:"size"`
	SHA256 string `json:"sha256"`
}

// NodeMark records persisted counters from the same exported DB snapshot.
// It is evidence for a later reconciliation, never permission to issue access.
type NodeMark struct {
	NodeID            string `json:"node_id"`
	ControlEpoch      int64  `json:"control_epoch"`
	CommandHighWater  int64  `json:"command_high_water"`
	UsageAckedSeq     int64  `json:"usage_acked_seq"`
	UsageCounterEpoch int64  `json:"usage_counter_epoch"`
	UsageCollectionID int64  `json:"usage_collection_id"`
}

type AccessMark struct {
	EngineInstanceID string `json:"engine_instance_id"`
	Version          int64  `json:"version"`
	AppliedVersion   int64  `json:"applied_version"`
}

type Manifest struct {
	FormatVersion     int          `json:"format_version"`
	PanelVersion      string       `json:"panel_version"`
	SchemaVersion     int64        `json:"schema_version"`
	PostgreSQLVersion string       `json:"postgresql_version"`
	CreatedAt         time.Time    `json:"created_at"`
	RestoreID         string       `json:"restore_id"`
	ControlEpoch      int64        `json:"control_epoch"`
	ChangeHighWater   int64        `json:"change_high_water"`
	Nodes             []NodeMark   `json:"nodes"`
	AccessStates      []AccessMark `json:"access_states"`
	Parts             []PartDigest `json:"parts"`
}
