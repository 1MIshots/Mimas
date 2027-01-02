# Independent raw archive digest review — 2026-12-31

## Scope

Review started from draft #131 commit
`5cb67bfd1d01daea5d006bbe51fc7bb73449f1d7`. This checks the local bounded
transport candidate with independently written fixtures. It does not execute
Panel cases, a mutation runner, Go, a database, an Actions workflow or live
artifact requests. The tiny committed case manifest is inert data; its final
statement raises if executed. Only ordinary Python tests, local Git fixture
operations and in-memory ZIP bytes are used.

The [GitHub artifact API](https://docs.github.com/en/rest/actions/artifacts#list-workflow-run-artifacts)
includes a digest on each artifact record. The candidate requires the selected
record's canonical `sha256:<64 lowercase hexadecimal characters>` and compares
it with the complete downloaded raw ZIP bytes before ZIP or receipt decoding.
A matching hash is not proof of uploader identity or successful job execution.

## Independent regression

A new fixture creates a trusted local two-group plan and independent run/job
and artifact-listing responses. Each selected artifact ID has its own recorded
raw ZIP digest. The same receipt is wrapped in two well-formed ZIPs with
identical expected IDs but different timestamps. Both individually decode to
the same receipt, yet their raw bytes and digests differ.

- The original raw ZIP with the corresponding selected listing digest passes
  the complete collector entry point.
- The second valid ZIP with the original selected digest is rejected before
  `_decode_receipt` is called; this is observed by a patched decoder spy, not
  inferred only from a failed final audit.
- Replacing the independently supplied selected metadata with the second ZIP's
  actual digest allows that valid replacement. Changing only receipt contents
  or adding a self-reported digest does not replace selected API metadata.

The first 19 independent tests were run on the original unchanged transport:
21 assertion failures, including malformed-digest subcases, reproduced the
missing check. They were then run on the candidate and passed; the final suite
adds two further missing-sibling and independent-plan checks, for 21 tests.
No alternate implementation or actual mutation case was constructed.

## Additional independent coverage

The new `test_mutation_digest_independent.py` covers:

- selected digest absent, wrong type, algorithm, prefix case, hash case,
  length, non-hex characters or trailing newline;
- exact selected ID binding with reversed listing order or another ID's bytes;
- old-attempt rows ignored even if their digest is invalid, but not allowed to
  close a missing current sibling;
- duplicate selected group artifact, repeated download and incomplete finish;
- unchanged raw and expanded byte budgets, stream closure and safe errors;
- a later provider callback cannot replace already cached listing metadata;
- matching raw digest cannot substitute for correct group, plan, attempt or
  completed successful current job.

The implementation review found no source blocker: full current-attempt
jobs/artifact selection still runs before content, the raw digest is taken from
the cached exact selected record, malformed digest is refused before download,
raw bytes are bounded and charged before hashing, and failure poisons the
single-use transport. Existing semantic ZIP/receipt tests now intentionally
rehash their replacement fixture bytes to keep exercising their original
semantic checks rather than merely stopping at the new digest check.

## Verification

The executor's exact implementation commit
`1e3a9e36b9a384334279ba21736007dcb21e810d` and report-only follow-up
`16da845aef33cfb248d97dfc6d28ba97867ae114` were fetched into this independent
checkout. The new tests do not import either executor test module or its fixture
helpers.

| Check | Result |
|---|---|
| New independent digest module | 21 PASS |
| Existing transport and independent provider fixtures plus both digest modules | 124 PASS |
| Full ordinary Panel Python discovery | 396 PASS |
| Tracked Markdown and diff checks | 175 files, 0 problems; diff PASS |

The parent will separately include both new digest modules in the explicit CI
self-test manifest when integrating parallel work. No workflow or manifest is
changed by this independent test/report commit.

## Boundaries

The provider and its complete listing responses remain independently trusted
caller capabilities, not authenticated merely because they are JSON. The
artifact-listing API does not bind an uploader job by this hash; future workflow
integration must constrain uploaders and preserve actual current jobs, all
required siblings, exact attempt and an independently derived plan.

`decode_receipt(raw)` alone remains a format decoder and does not receive
trusted metadata. The integrity check applies to `BoundedTransport` collection.
The network provider's existing DNS/header hard-wall-time limitation is not
changed by this work. There is no live sharding, artifact uploader, production
activation, full mutation coverage, hosted success or release claim here.
