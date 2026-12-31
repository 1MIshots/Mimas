# Local group receipt producer — 2026-12-31

## Scope

Exact starting draft #131 commit:
`5cb67bfd1d01daea5d006bbe51fc7bb73449f1d7`.

This change provides a **local inert producer**, not a mutation runner, CI
scheduler, uploader, aggregate verdict, or authenticated GitHub integration.
Tests use benign labels (`amber`, `blue`, `cyan`, `denim`) in a tiny committed
fixture whose source raises if executed. Only AST planning reads that source.
No real Panel case, Go command, database, network call, credential, artifact
upload, workflow dispatch, or production service is used.

Files added:

- `panel/mutation_producer.py`;
- `panel/test_mutation_producer.py`;
- this report.

The parent will separately wire the new test modules into the existing explicit
self-test manifest. No workflow, timeout, cache, source catalog, runner execution
path, or unrelated planned-job skip is changed here.

## Trusted inputs and result contract

`produce(checkout, context, planner, group, job_id, outcome, selector, max_groups)`
first calls the existing collector's `prepare` entry point. The plan is freshly
derived from the clean verified checkout and separately trusted selector;
a downloaded plan is not accepted. The trusted invocation supplies the current
group and job ID independently from the observed outcome.

A successful outcome must contain exactly:

- current identity, exact derived plan digest, assigned group and job ID;
- `status=completed`, `conclusion=success`, integer `exit_code=0`;
- an ordered list of exactly the assigned cases, each with explicit
  `status=success`, with no extra fields, omissions, duplication or reordering.

Foreign/mixed identity, incomplete/unsuccessful observations, unplanned cases,
wrong group/job binding, or malformed fields fail with one safe error and no
artifact. The existing per-group log auditor must also accept the generated log
before packaging. Labels that cannot form an exact line-oriented log are
refused rather than converted into a misleading receipt.

The producer creates one regular, owner-readable `receipt.json` member in a
single in-memory stored ZIP. The member timestamp, permissions and encoding
are fixed; repeated equivalent inputs yield identical bytes. The returned
artifact has the existing exact run/attempt/group name, receipt object, ZIP
bytes and `sha256:<hex>` of those **raw ZIP bytes**. Names and a matching digest
are content binding, not uploader authentication or evidence a real job ran.
The collector must independently check actual current job metadata, selected
artifact IDs, all required siblings and the exact trusted plan.

Inputs' canonical serialization and the complete plan are capped at 1 MiB;
there are at most 10,000 result rows, and existing receipt/archive byte limits
apply to the emitted ZIP. These limits do not claim a byte-for-byte Python heap
or hard process wall-time bound. Existing verified-Git timeouts apply to its
subprocesses. The checkout is checked again before returning the artifact.

## Legacy events, selection and CLI

Mutation-specific `all` remains independent from the global `full` flag.
Changed selections, conservative all fallback, and the required empty changed
group retain the existing planner's behavior. Non-PR full events retain
`legacy-all`; planned PR Panel skips retain `planned-skip`. Neither emits a
receipt or accepts grouped outcome inputs, and neither is turned into an
aggregate CI success by this producer.

The CLI accepts separately trusted context/planner/outcome JSON files and an
optional trusted selection file. Reads are bounded local regular-file inputs.
On success it prints JSON with ZIP bytes represented as `zip_base64`; no file
or network write is performed. Duplicate object keys and nonfinite objects are
rejected through the existing strict JSON decoder. Errors print only
`group producer: invalid input` and exit 2, without a partial stdout artifact.

## Verification

`PYTHONPATH=panel python3 -m unittest -v test_mutation_producer`:
**17 tests PASS**.

Coverage includes:

- actual producer output through the existing bounded collector entry point,
  with independently supplied fake current run/job/artifact metadata and exact
  selected ZIP paths;
- full concrete `GitHubReadProvider` chain using an injected fake HTTP sender,
  real scoped provider request/redirect handling and credential-free archive
  requests (no socket or network use);
- both global full/all combinations, changed subset, empty selection and
  conservative all fallback;
- receipt/ZIP exact equality and raw digest, deterministic output;
- missing sibling, unsuccessful job, stale attempt name and artifact-name
  collision refusing batch completion;
- wrong identity/plan/group/job, nonzero or Boolean exit code, incomplete,
  duplicate, unplanned, reordered and unsuccessful result observations;
- oversized input/archive/result count, dirty checkout and selector mutation;
- a generic Unicode line-separator label that cannot safely form a receipt log;
- real CLI success decoding, and safe failure with empty stdout;
- legacy/skip paths without artifact or synthetic PR identity.

Transport fixtures include the selected raw ZIP digest for the independent
archive-integrity workstream. That transport change is separately reviewed;
this producer alone does not establish that a downloader checks digests.

## Boundaries

A caller can fabricate an outcome; this interface validates its binding and
completeness, not its authenticity. No job uploader policy or credentials are
introduced, and no workflow invokes the module. All fixture success observations
are synthetic. This does not resolve full hosted Panel cancellation, enable
sharding, demonstrate speed-up, prove network deadlines, or authorize a merge,
release, live Telegram delivery or production action.
