# Raw archive digest binding — 2026-12-31

## Scope

Exact input: draft #131 at
`5cb67bfd1d01daea5d006bbe51fc7bb73449f1d7`.
This changes the **local bounded transport**, not a workflow, job graph, runner,
selection catalogue, timeout, Go setup, or aggregate verdict. No real artifact,
API request, credential, Go command, database, or mutation case was executed.

[GitHub's artifact listing API](https://docs.github.com/en/rest/actions/artifacts#list-workflow-run-artifacts)
includes a digest such as `sha256:<hex>`. The candidate now requires the
canonical lowercase SHA-256 form for every selected archive when it is read.
This is a fail-closed local contract: missing, null, malformed, noncanonical,
wrong-algorithm, or mismatching digests are errors, never a warning or fallback.

## Exact binding and order

`BoundedTransport.download_receipt(id)` still first validates complete
attempt-specific job pages and run-scoped artifact pages against the trusted
plan/context. It then:

1. Locates the row for that **exact already selected artifact ID** in the
   bounded, cached, independently supplied listing pages.
2. Requires its `digest` to match `sha256:[0-9a-f]{64}` before opening the ZIP
   download path.
3. Downloads only the generated artifact-ID path, subject to the existing
   per-response and cumulative byte limits and stream cleanup.
4. Compares SHA-256 of **all raw downloaded ZIP bytes** with that listing digest,
   before ZIP/member/JSON decoding or decompression.
5. Continues the existing strict archive decoder, receipt identity/plan/job
   audit, required-group checks, final run snapshot and checkout verification.

An artifact URL or digest inside a receipt is not a fallback. Another selected
artifact's digest cannot substitute for this ID. Unselected old-attempt rows
remain ignored even if they have no valid digest. Provider values changed after
listing collection cannot silently update the cached expected digest. Any
failure poisons the single-use transport; it cannot finish or resume afterward.

The existing semantic archive fixtures now explicitly update their independent
listing digest when deliberately changing archive/receipt contents. This keeps
CRC/framing, size/expansion, malformed JSON, and wrong receipt-identity tests
exercising their original checks rather than failing prematurely at digest
comparison. This helper is test-only; the production transport never derives
its expected digest from downloaded bytes.

## Verification

Ten new ordinary tests in `test_mutation_archive_digest.py` cover:

- aligned two-group collection and decoding;
- one valid receipt and the same expected IDs wrapped in two different valid
  ZIPs (stored versus deflated): the aligned ZIP passes; the changed bytes with
  the original digest fail **before the decoder is called**;
- missing and noncanonical selected metadata, refused before any ZIP request;
- cross-ID digest substitution and receipt-provided digest fallback;
- old-attempt invalid digests ignored, matching hash with wrong receipt job
  still rejected by the independent receipt audit;
- matching hash with invalid ZIP still rejected by the strict decoder;
- poisoned-adapter reuse and cached-listing immutability.

The same focused valid-receipt/different-ZIP test was run against the **exact
original unmodified transport module** loaded from the input commit in a
separate temporary module directory. It failed because `_decode_receipt` was
called once on mismatching raw bytes. This was an ordinary regression test,
not a mutation runner or authored security mutation.

| Check | Result |
|---|---|
| New digest tests + existing transport/independent transport/independent provider tests | 103 PASS (10 new + 93 existing) |
| New focused regression against the exact old transport | expected FAIL: decoder invoked on mismatching bytes |
| Full ordinary Panel Python discovery (including the new module) | 375 PASS |
| Markdown check of committed candidate | 174 files, 0 problems |
| `git diff --check` | PASS |

The parent will register the new module in the explicit self-test manifest and
verify the combined producer/transport checkout. This report does not claim a
new hosted run or that the local collector is enabled in Actions.

## Boundaries

A digest only binds downloaded bytes to the selected independently fetched
listing metadata. It **does not authenticate that metadata**, prove the uploader
job, prove job success, or replace current-attempt endpoints, required siblings,
verified checkout identity, independently derived plan, or the final CI gate.
The caller still supplies a trusted provider, event/planner/selector and GitHub
metadata; uploader restrictions remain a separate future integration concern.
Existing provider DNS/header slow-drip hard-wall-time limitations are unchanged.
Hashing does not widen existing ZIP or cumulative input/expansion bounds, nor
establish a hard process RSS limit.
