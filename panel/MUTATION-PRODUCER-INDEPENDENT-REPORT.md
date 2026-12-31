# Independent inert receipt producer roundtrip — 2026-12-31

## Scope and exact inputs

The independent review starts from draft #131 commit
`5cb67bfd1d01daea5d006bbe51fc7bb73449f1d7`. The producer implementation reviewed is
executor commit `2085d2037dcb33924df21d9654cc348446953e61`, with test/report-only
follow-up `ab0157d4c9a0131265f1ccb791ebe1eca417c49c`. The separately reviewed raw
archive-digest contract is commit `1e3a9e36b9a384334279ba21736007dcb21e810d`.

This task adds only the independent test module and this report. It does not
publish a workflow, call GitHub, upload/download an actual artifact, execute a
mutation case or runner, or use Go, PostgreSQL, real credentials or Telegram.
The tiny committed `CASES` fixtures are parsed as data; an unconditional
exception after the literal ensures accidental execution is not benign.

## Independent entry points and checks

[`test_mutation_producer_independent.py`](test_mutation_producer_independent.py)
contains **25** independent test functions. Its fixtures make real temporary Git
commits and invoke the public producer API. A separate fake byte provider is
constructed from the produced ZIPs and API-shaped metadata; the real bounded
transport and collector then read those bytes through their generated paths.
There is no import from the executor's producer test module.

The main positive path requires two independently named current-attempt
artifacts, distinct successful job IDs, exact source-order membership, both run
snapshots, a complete audit, and closed streams. It does not accept a last-writer
matrix output as evidence for two groups. The tests separately cover:

- mutation-specific all mode for both global `full=true` and `full=false`;
- changed selections returned in a different order, requiring source order;
- empty changed selection as one required zero-case group, not a skip;
- distinct names, receipt identity and ZIP digests for a new attempt;
- deterministic single-member ZIP bytes and the raw SHA-256 digest;
- unmodified non-PR full paths and planned Panel skip without reading a checkout
  or emitting an artifact/aggregate-success claim;
- rejection of missing, repeated, foreign or out-of-order observations;
- rejection of non-completed/failed/cancelled/skipped outcomes, nonzero exits,
  boolean/string exits, and non-successful individual results;
- rejection of foreign run, attempt, repository, event, head, base, tree, plan,
  group or job, including boolean job IDs and unknown object fields;
- input-size refusal before planning and a dirty checkout refusal;
- complete output detachment from the mutable caller observation;
- missing sibling, duplicate artifact name, previous-attempt substitution,
  current failed job, and late run-attempt/checkout changes at collection.

The actual public CLI is also run in a subprocess, with caller-controlled JSON
files outside the checked-out Git fixture. Its `zip_base64` output decodes to the
same bytes produced by the API, with the same receipt and digest. Duplicate JSON
keys, invalid shapes, NaN, invalid UTF-8 and an oversized input file produce exit
2, no stdout artifact, and only the fixed safe error message. No file is written
into the checked-out source.

## Archive integrity is separate from receipt identity

The independent roundtrip includes the same valid receipt and IDs in two
well-formed ZIPs with different raw bytes (stored versus deflated/timestamped).
Both ZIPs are explicitly accepted by the receipt decoder and contain the exact
same receipt. The selected artifact listing retains the first ZIP's raw digest.

With the original transport, the mismatched ZIP reached `_decode_receipt`, so the
independent pre-decode assertion failed. With the digest candidate, the aligned
positive roundtrip passes, while the mismatched ZIP is refused before that
function is called. No source weakening or actual mutation case was constructed
or executed for this comparison.

The listing in this test is an explicitly trusted fixture capability. The
producer's own digest must not substitute for independently fetched metadata.
Matching bytes cannot attest the uploader or turn a failed/missing current job
into success; independent failed-job and missing-sibling scenarios still fail.

## Results

The following ordinary test command was run in the independent checkout with
the exact producer commits and archive-digest candidate above:

```sh
PYTHONPATH=panel python3 -m unittest -v \
  test_mutation_producer test_mutation_producer_independent \
  test_mutation_transport test_mutation_transport_independent \
  test_mutation_archive_digest
```

Result: **122 tests PASS**, comprising 17 executor producer tests, 25 independent
producer tests, 70 existing transport tests and 10 digest tests. This includes
the executor's concrete `GitHubReadProvider` path with an injected fake HTTP
sender, in addition to the independent byte-provider path.

The parent must wire the new test modules into the existing explicit self-test
manifest and verify the combined checkout there. This review does not modify
that shared manifest. Markdown and `git diff --check` were also checked for the
committed report/test change.

## Trust and deployment boundaries

The producer validates caller-provided observations. It does not establish that
any real case actually ran or that a job passed; the collector separately checks
independently obtained current-attempt job state. Trusted planner, selector,
context and checkout identity must not be copied from an artifact. Hashes bind
content, not authority. API artifact metadata cannot by itself prove which job
uploaded an artifact; a future trusted workflow must constrain uploaders.

No local artifact enables grouped jobs or sharding in the current workflow. The
non-PR legacy full path and existing aggregate gate remain authoritative. There
is no full hosted CI, complete Panel coverage, performance, or release claim.
The provider's previously documented DNS/header slow-drip hard wall-time limit
and real redirect destination policy remain separate future integration work.
No new source blocker was found in the producer implementation reviewed here.
