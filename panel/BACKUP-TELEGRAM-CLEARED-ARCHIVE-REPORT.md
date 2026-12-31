# Cleared delivery metadata through a real archive — 2026-12-31

## Scope and coverage audit

Base: draft #132 at `9b20f5caee24744dae93131f0d47c4989a1f7bdb`.
Only a new Linux functional test and this report are changed. No production
implementation, cryptography, authorization policy, migration, workflow, route,
worker or Telegram integration is modified.

The existing tests already cover:

- `TestRestoreRefusesBeforeChangingAnything`: bad trusted digest, nonempty
  target, host-file/version/CA errors;
- `TestRestoreFailureLeavesNoUsablePanel`: failed load, state/KEK mismatch and
  data/mark checkpoints;
- delivery restore loader failures, queue suspension errors, late callbacks,
  reset fences and no automatic replay;
- actual populated current-reference and stale-reference archive restoration;
- lifecycle Clear/Set CAS against a database without an intervening archive.

Repeating one of those would add little evidence. The new scenario instead
covers a cleared, versioned metadata row surviving **actual** archive creation
and restoration while its old encrypted credential remains present. Clear is
not first-run state: its revision must not reset or cause token auto-selection.

## New functional scenario

`TestDeliveryArchiveClearedMetadataRetainsTombstoneWithoutRebind` uses the real
`Create` → encrypted age archive → `Restore` entry points, the existing
application-role vault/Ring/metadata store and a fresh empty PostgreSQL target.
All credentials, KEKs, chat identifiers and archive contents are synthetic.

1. Persist one synthetic token and metadata at revision 1, then Clear at
   revision 2. Require the exact empty tuple with revision 2.
2. Rotate the source KEK for the backup, create the real encrypted archive,
   then configure the live source at revision 3 **after** backup.
3. Restore the archive into a fresh database. Require the recovery mark,
   exact archived empty revision 2 and cleaned temporary restore files.
4. Open the restored KEK/Ring and confirm the retained synthetic credential
   still decrypts through its exact reference. Its presence does **not** make
   the empty metadata row configured; the strict metadata Loader refuses it.
5. Explicitly construct the trusted lifecycle owner with the restored store,
   the existing confirmed-Administrator adapter and a real separate local
   queue. `Load` returns an unconfigured state with revision 2 and no pair,
   authorization request, probe or delivery.
6. Attempt Set with pre-Clear expected revisions 0 and 1. Both must return the
   exact metadata-conflict error, no binding and an unchanged SQL tombstone.
7. Only explicit authorized Set at expected revision 2 produces revision 3
   and a fresh **disabled** pair. It does not activate the queue.
8. The separately preserved pending archive remains suspended with zero
   attempts; even explicit queue activation cannot replay it without a fresh
   enqueue. The test sender and prober remain unreachable.

The queue is **not** claimed to be an archive part. The lifecycle owner is
explicitly constructed by the test after restore; `Restore` does not
construct/invoke it automatically. Thus this is a composition acceptance test,
not proof of production restore-to-delivery wiring.

## Verification

The named test is run normally and with `-race`, with PostgreSQL mandatory:

```sh
go test -count=1 -v -run '^TestDeliveryArchiveClearedMetadataRetainsTombstoneWithoutRebind$' ./panel/internal/backup
go test -race -count=1 -v -run '^TestDeliveryArchiveClearedMetadataRetainsTombstoneWithoutRebind$' ./panel/internal/backup
go vet ./panel/internal/backup
```

A fresh disposable PostgreSQL 18.7 cluster listens on loopback only, with Unix
sockets disabled. It is started, tested, stopped and removed by the same shell.
Go is verified 1.27.4 with `GOTOOLCHAIN=local`. Actual `pg_dump` and `pg_restore`
are PGDG 18.7; their extracted package and libpq dependency bytes were matched
to the signed PGDG metadata verified by the parent. No system installation,
user file, real archive, real credential, VPS, account or network delivery is
involved.

The exact named test passed normally (0.60 s test; 0.604 s package) and with
`-race` (0.63 s test; 1.641 s package), one top-level test each, zero failures
or skips. `go vet ./panel/internal/backup`, 175 Markdown checks and
`git diff --check` passed. The temporary server was stopped and its directory
removed. These commands select
one new test, not the whole package or a full hosted workflow.

## Limits

This does not prove physical interruption/power-loss behavior, restore of a
real user's data, live Telegram, automatic route/worker dispatch, instant
revocation of an ongoing due batch, exactly-once delivery, real-session
acceptance or release readiness. The unchanged Clear CAS revision is not an
anti-rollback guarantee across full database restoration.
