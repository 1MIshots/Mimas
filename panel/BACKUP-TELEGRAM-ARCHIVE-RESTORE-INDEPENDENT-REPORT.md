# ADR-0029: independent populated-archive restore check

Date: 2026-12-30. Base: `b88d06111f7ca24b855d0ebd1d2941e51504df94`
(PR #132, staging-only). This is test-only evidence, not application wiring or
release acceptance. No production code, SQL, cryptography or authorization rule
was changed.

## Independent scenario

`TestDeliveryArchiveIndependentStaleReferenceRequiresExplicitRepair` uses the
existing `Create` and `Restore` entry points, not a SQL row copy or DB reopen:

1. Migrate a fresh disposable PostgreSQL database and open the ordinary app role.
   Create a synthetic encrypted Telegram credential and save chat/exact token
   reference metadata at revision 1.
2. Rotate the vault credential to revision 2 **without** changing metadata. This
   is a legitimate stale state because these are separate transactions. Read
   confirms that the saved tuple is configured but its exact ref is not current.
3. Make a real two-recipient age archive with the existing snapshot/dump path.
   Restore that ciphertext using its complete SHA-256 into a distinct empty
   database with the existing `Restore` path. Confirm the new recovery mark.
4. Open the restored KEK and vault under the restored ordinary app role. The
   metadata revision and old exact reference remain unchanged and stale. The old
   credential ref never invokes its token callback; the archived current exact
   ref decrypts the expected synthetic value. The loader rejects the stale tuple
   instead of silently substituting the newer ref.
5. Using inert authorizer/prober/queue dependencies, first enable a synthetic
   process-local prior settings marker. Loading the restored stale tuple revokes
   that marker, suspends once more, returns no new marker, and performs no probe.
6. Only a separate explicit metadata CAS repair binds the archived current ref.
   Its subsequent load creates a fresh **disabled** marker with the exact repaired
   chat/ref and advances metadata revision once. It does not probe or dispatch.

The intentionally prior active marker is a test setup, **not** a persisted
`enabled` field or evidence of live Administrator/session checks. The independent
scenario uses a queue suspension spy, not a worker or sender. The executor's
separate current-ref archive test exercises a real isolated local delivery queue
with an inert sender; its queue ledger is explicitly separate from the archive.

## Verification

Actual selected commands on an isolated loopback PostgreSQL 18.7 server:

```sh
go test -count=1 -v ./panel/internal/backup \
  -run '^TestDeliveryArchiveIndependentStaleReferenceRequiresExplicitRepair$'
go test -race -count=1 -v ./panel/internal/backup \
  -run '^TestDeliveryArchiveIndependentStaleReferenceRequiresExplicitRepair$'
```

Both passed: 1 top-level test each, no failures or skips. Test elapsed time was
0.65 s without race and 0.67 s with race (race package 1.698 s). Go 1.27.4 was
used with `GOTOOLCHAIN=local`; PostgreSQL was mandatory, never optional. The
server was stopped and its temporary cluster removed by the same shell.

The actual dump/restore tools were PGDG `postgresql-client-18` 18.7; the extracted
libpq dependency was 19.0. Their exact package bytes were checked against signed
PGDG metadata before use. The parent verified official signing fingerprint
`B97B0AFCAA1A47F044F244A07FCC7D46ACCC4CF8`, the `InRelease` signature and
`Packages.gz` SHA-256 before matching both package hashes. No system package,
payment, account, VPS or user file was changed.

## Combined candidate verification

The executor's exact commit `7ad34f80a76bc1066f83638964fdeb2dc759d018`
was fetched and cherry-picked into the independent checkout, with only the new
independent test/report added. The two actual archive tests were then exercised
together, through the same real entry points, on another fresh local cluster:

| Check | Result |
|---|---|
| Both named tests, normal `-count=1 -v` | 2 top-level PASS, 0 failures/skips; package 1.228 s |
| Both named tests, `-race -count=1 -v` | 2 top-level PASS, 0 failures/skips; package 2.188 s |
| `go vet ./panel/internal/backup` | PASS |
| Markdown check | 173 files, 0 problems |
| `git diff --check` | PASS |

No existing Go implementation or test was modified. The new independent scenario
has no dependency on the executor's new helpers; it uses only baseline fixture
helpers. The combined command selects these two tests, not the full package.

## Review and boundaries

The executor's current-ref test was independently read: it requires the archived
revision 2 rather than a source revision 3 written after backup, checks restored
recovery state and exact token resolution, and composes an explicit disabled
restore boundary with a separate real queue. Settings enable is not treated as
queue activation; even explicit queue activation cannot replay a suspended row
without a fresh enqueue. No source blocker was found in that test.

These tests cover normal completed local archive creation and restore. They do
not prove physical crash/power-loss behavior, interruption recovery, real
Telegram, production route/worker integration, instant cutoff of a due batch,
end-to-end exactly-once delivery, or secure authorization of a real session.
`Restore` does not automatically construct/invoke a delivery boundary. The tests
explicitly compose existing components after restore; a future production
lifecycle owner still needs separate wiring and acceptance. Full hosted CI and
real-host A2/R5/R22 acceptance are not claimed here.
