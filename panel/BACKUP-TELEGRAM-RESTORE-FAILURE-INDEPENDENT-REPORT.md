# Independent restore refusal and retry composition — 2026-12-31

## Scope and coverage distinction

Base: draft #132 at `9b20f5caee24744dae93131f0d47c4989a1f7bdb`.
The executor's new cleared-metadata archive test is committed separately at
`e76213cad0734d88b1554c1907fbc5df6d713496`. This independent contribution
contains only one new Linux test and this report. No production code,
cryptography, authorization, workflow, migration, route or worker is changed.

The baseline already tests invalid trusted digests, failed restore steps,
metadata-loader failures and successful current/stale-reference archives.
The executor adds a different case: a cleared versioned metadata tombstone
surviving a real archive while its old credential remains present. I reviewed
that test: it requires the exact archived empty revision 2, refuses pre-Clear
CAS revisions 0 and 1 without a SQL change, permits only explicit revision-2
reconfiguration, and keeps the separate queue suspended. No blocker was found.

This independent test covers an **explicit caller sequence** across a failed
archive operation, then a valid retry:

`TestDeliveryRestoreIndependentWrongRecipientResetAndRetry`

1. Use real application-role Ring/vault/metadata and `Create` to generate a
   synthetic populated encrypted archive for two generated recipients. Obtain
   its real trusted SHA-256 and verified `PreparedDelivery` snapshot.
2. Load and explicitly enable prior settings with an inert authorizer/prober,
   then activate a real separate Linux queue and enqueue that verified archive.
   Require one probe and a pending row with zero attempts.
3. Explicitly call the delivery boundary's `Reset` **before** invoking Restore.
   This is a caller obligation in the test, not an action performed by Restore.
4. Call actual `Restore` using an unrelated generated identity but the correct
   archive SHA-256. Require `ErrArchive`, no usable restore ID, an unchanged
   empty target database and no host/temporary files. This is ordinary
   non-recipient refusal, not cryptographic weakening or key reconstruction.
5. Require the old activation marker to be unusable, zero sends, no additional
   probe and the exact old queue row suspended with its zero-attempt budget.
   Even a separate deliberately modelled queue activation must not replay it
   without a fresh enqueue; disable the queue again afterward.
6. Retry the same ciphertext into the same still-empty target using one real
   recipient. Require successful Restore, but no revived old grant or queue.
7. Explicitly open the restored application-role metadata store and invoke its
   strict Loader through the boundary. Require a fresh, exact, **disabled** pair
   and the unchanged suspended ledger row, with no probe or send.

The loader remains a read-only metadata callback. Restore is deliberately not
run inside that callback. The queue is a separate preserved local ledger, not
an archive part. No API, live Telegram destination, real user credential,
archive, host or session was used.

## Verification

The named independent test was run normally and with `-race` against mandatory
PostgreSQL 18.7. Both passed: one top-level test each, zero failures or skips.
Normal test/package elapsed time was 0.67/0.679 s; race test/package was
0.55/1.571 s. `go vet ./panel/internal/backup`, 174 baseline Markdown files and
`git diff --check` passed.

The executor's exact commit was then cherry-picked into the independent
checkout (local `f05a423`, identical executor tree), without modifying its new
test. Both new named tests were exercised together through the real entry
points on another fresh local cluster:

```sh
go test -count=1 -v -run '^TestDelivery(ArchiveClearedMetadataRetainsTombstoneWithoutRebind|RestoreIndependentWrongRecipientResetAndRetry)$' ./panel/internal/backup
go test -race -count=1 -v -run '^TestDelivery(ArchiveClearedMetadataRetainsTombstoneWithoutRebind|RestoreIndependentWrongRecipientResetAndRetry)$' ./panel/internal/backup
go vet ./panel/internal/backup
```

| Check | Result |
|---|---|
| Two named tests, normal | 2 top-level PASS, 0 failures/skips; package 0.917 s |
| Two named tests, race | 2 top-level PASS, 0 failures/skips; package 1.920 s |
| Backup vet | PASS |
| Markdown check before this report | 175 files, 0 problems |
| Final Markdown check including this report | 176 files, 0 problems |
| Diff check | PASS |

Go was verified 1.27.4 with `GOTOOLCHAIN=local`. The fresh disposable PostgreSQL
18.7 server listened only on loopback with Unix sockets disabled. It was
started, tested, stopped and removed by the same shell. Actual PGDG
`pg_dump`/`pg_restore` 18.7 and the extracted libpq dependency were used; their
package hashes and signed repository metadata were verified by the parent.
Nothing was installed in the system. These commands select two new tests,
not the full package, a physical interruption experiment or a hosted workflow.

## Limits

The unchanged `Restore` function does **not** construct, reset, load or activate
a delivery boundary. The test explicitly composes those components; a future
production lifecycle still needs separate wiring and acceptance. A failure
must not be described as automatically revoking a previously active boundary
without the caller's Reset. Successful retry does not mean automatic activation.

This test does not prove a hard stop of an already-started due batch,
end-to-end exactly-once delivery, physical crash/power-loss recovery, real
Telegram, full hosted CI or release readiness. The executor's CAS tombstone
property is not an anti-rollback guarantee across full database restoration.
