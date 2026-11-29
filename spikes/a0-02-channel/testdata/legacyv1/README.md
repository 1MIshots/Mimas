# Frozen Node v1 fixture

These six Go files are byte-for-byte LF snapshots from commit
`89cf0cc404040883f43e3c55a4fff203887739c0`, before contract v2 and heartbeat.
`manifest.json` records their SHA-256 checksums. `TestFrozenV1SourcesUnchanged`
checks them; `TestPanelNWithUnmodifiedPreviousNode` imports the old client and
Agent and talks to the current Panel over real TLS/HTTP2 and polling.

Do not modernize this fixture or import it outside tests. It intentionally
preserves old behavior, including absence of periodic heartbeat. This is an
A0 wire-contract compatibility test, not compatibility between released Agents.
