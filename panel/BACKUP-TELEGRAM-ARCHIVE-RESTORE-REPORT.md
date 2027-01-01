# Populated delivery metadata: actual archive restore acceptance

Date: 2026-12-30. Base: `b88d06111f7ca24b855d0ebd1d2941e51504df94`
(PR #132, staging-only). Production implementation is unchanged.

## New evidence

`TestDeliveryArchiveRestorePopulatedCurrentPairStaysDisabled` exercises the
existing `Create` and `Restore` entry points, not a copied SQL row or a database
reopen. It uses disposable PostgreSQL databases, the real encrypted token vault,
metadata store, KEK/DEK handling and an age archive. Every token/chat/key is
synthetic. No request goes to Telegram or another external service.

1. Persist token and whole chat/exact-reference tuple, then rotate both to
   revision 2 before creating the encrypted archive.
2. Rotate the source token and metadata to revision 3 after backup. Restore into
   an empty database from the verified original ciphertext and trusted digest.
3. Verify the actual restore recovery mark, restored metadata revision 2 and its
   exact current vault reference. The restored KEK opens exactly the archived
   revision-2 plaintext through `WithToken`; revision 1 and the later source
   revision 3 do not reach the callback.
4. Model a separately preserved local delivery queue with the actual verified
   archive pending. This ledger is **not** an archive part. Constructing the
   boundary suspends it. An explicit trusted restored-store load replaces a
   synthetic previously enabled binding with a fresh disabled version, revokes
   the old version and does not probe or dispatch.
5. Even explicit later settings enable does not activate the queue. Deliberate
   separate queue activation without a new verified enqueue leaves the old row
   suspended with zero attempts and invokes no sender.

The local authorizer, harmless probe and queue sender are inert test doubles.
This composes existing components explicitly; it is not evidence that the panel
restore command already constructs a delivery boundary. Source inspection finds
no registered production caller/route/worker doing that integration.

## Tools and scope

- Go 1.27.4, PostgreSQL server 18.7 and PostgreSQL client tools 18.7.
- Client `postgresql-client-18` version `18.7-1.pgdg13+5`, downloaded from the
  [official PGDG repository](https://apt.postgresql.org/pub/repos/apt/) and
  extracted only under a temporary directory, not installed into the system.
  SHA-256: `7fe43472fc8eb12f7d3f376fcb2c809f659c3d5722e4d13dd8834066cd6a289b`.
- Dependency `libpq5` version `19.0-2.pgdg13+1` satisfies the client's declared
  `>= 18.7` dependency; SHA-256:
  `59bbd0c699f9f08567afbfe080d8db70b386a27562e0f3b47a214e7a39ee40ac`.
- Parent independently verified official PGDG signing-key fingerprint
  `B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8`, the `InRelease` signature and
  signed `Packages.gz` checksum before the integration run.
- Local loopback-only temporary cluster, no Unix socket, mandatory database
  variable. Cluster started, tests run and cluster stopped in one shell.
- The new test is Linux-only because it includes the real durable queue backend.
  It does not claim Windows runtime or native accessibility coverage.

## Results

| Check | Result |
|---|---|
| Named actual archive test, `go test -count=1 -v` | 1 top-level PASS, 0 failures/skips (test 0.48 s) |
| Same test, `go test -race -count=1 -v` | 1 top-level PASS, 0 failures/skips (package 1.675 s) |
| `go vet ./panel/internal/backup` | PASS |
| Markdown check | 172 files, 0 problems |
| `git diff --check` | PASS |

Both test commands used `MIMAS_TEST_DATABASE_REQUIRED=1`. Temporary cluster
cleanup was verified after the shell exited. Two preliminary fixture mistakes
(opaque KEK value used as raw bytes, then a token store retaining the old KEK
handle after explicit KEK rotation) were corrected before these final passes;
no production code was changed.

Results below apply only to the named test and exact local candidate, not the
full Panel package or hosted CI. The previous #132 hosted archive pass is
separate evidence, without populated delivery metadata acceptance.

No production deployment, endpoint/worker registration, live activation,
exactly-once delivery, instantaneous interruption of an already-started batch,
anti-rollback across database restoration or release acceptance is claimed.
