# Local inert orchestration rehearsal

Date: 2027-01-01. Exact starting PR #131 head:
`76d98f7f4757f844849005046c0d331e6947191d`.

## What changed

`mutation_orchestration.py` adds a **local-only rehearsal**, not a workflow or
an enabled CI gate. It calls the existing `mutation_collect.prepare` to derive
the exact verified checkout plan; the existing `mutation_producer.produce`
creates each inert receipt ZIP. The real bounded `mutation_transport.collect`
then validates the generated API-shaped fixtures, bytes/digest, current attempt,
exact job/group assignments and complete case manifest. No catalog source is
executed. The test source is four harmless literal labels followed by a raising
statement which would fail if someone executed it.

Exactly one separately assigned ordinary baseline is mandatory for a grouped
PR: `postgresql`, `TestA2Lifecycle`, `TestRecoveryFromTheSameBackupTwice` must
appear exactly once in that order, each successful. A missing, duplicate,
failed, cancelled, skipped or partial baseline refuses the fixture **before**
producing group receipts. Success of all group observations cannot replace it.
Identity is type-validated and bound to the exact run, attempt, head/base/tested
tree, independently supplied API head, plan digest and assigned job ID.
Baseline is not a group, and no group reruns it.

Trusted assignments are a separate input, not inferred from observations.
Every baseline/group has a unique positive job ID and distinct canonical
workspace/database labels. These are **synthetic allocation labels only**:
no directory, PostgreSQL instance or database is created here. The declared
schedule has the baseline once, followed by parallel groups depending on it.
A live integration would still need to enforce that topology and isolation.

The fixture's `needs.changes.outputs` must equal the separately supplied
planner, so it cannot quietly narrow the plan. For grouped rehearsal only,
`needs.panel.result` must explicitly be `local-groups`, never a supplied success
or known failure. After successful local baseline/group validation the harness
passes a derived Panel success **only to the unchanged, fixed module-adjacent**
`.github/ci/verdict.py` subprocess. That script still rejects missing, unknown,
failed or wrongly skipped unrelated jobs. The fixture checkout does not select
which verdict code runs. No workflow consumes `rehearsal_complete`.

Mutation-specific all/changed remains independent of global full. An empty
changed selection still needs a successful baseline and the one empty group.
Docs-only planned skips have no baseline, group or audit. Non-PR push/manual
triggers preserve their original strict full/all path and require the original
Panel result through the existing verdict, without fabricated PR identity or
receipt.

## Entry point

The public entry point and tested CLI are:

```text
python3 panel/mutation_orchestration.py --checkout CLEAN_SYNTHETIC_GIT_CHECKOUT \
  --context context.json --planner planner.json \
  --assignments independently-assigned.json --fixture observations.json \
  --max-groups 2
```

Optional `--selection` is a separately trusted local fixture (not artifact
content). Every input file is a bounded regular local file. Assignments are an
array of `{name, job_id, workspace, database}`. Fixture keys are `needs` and
`observations`; each observation has `name`, `api_head_sha`, `outcome`,
`phases_ms`. Outcome uses the existing producer schema, with the reserved name
`baseline` for the three baseline checks. Phases have exactly `setup`, `work`,
`upload`, `cleanup`, each an integer 0..86400000 milliseconds. Inputs are
copied, not mutated. Invalid fixtures return exit 2 with a fixed sanitized
message and no partial success output. The original verdict's refusal returns
exit 1 and `rehearsal_complete: false`.

## Timing and tests

18 implementation tests PASS (`6.491s`) including the public CLI (0/1/2), real
producer→raw ZIP→bounded collector chain, no external socket connection,
baseline/identity/assignment/check omissions and duplicates, group failures,
planner narrowing, original unrelated-job verdict, all/changed/empty/fallback,
legacy paths, dirty checkout refusal and sanitized errors. The independent
review also noticed that Python equality alone accepts integer/float identity
values; all observed identities now go through the existing strict identity
validator before comparison. It also found that plain JSON list parsing
silently accepted a duplicate assignment key; list files now use the same
strict duplicate-key/nonfinite parser as object files.

One actual harmless local four-label/two-group rehearsal took
`0.20681954399998403s` wall time, measured by the harness. That is local Git,
Python, ZIP and fixture processing only, **not an Actions timing estimate**.
The fixture separately declared baseline phase total 16ms and group totals
26ms/36ms, so the hypothetical dependency schedule has **52ms critical path**
and **78ms summed runner time**. These declared numbers are intentionally not
mixed with the measured local wall time, do not predict the 1,118-case catalog,
and do not determine a shard count or compute budget. Setup/work/upload/cleanup
remain visible separately.

The parent will integrate the new test modules in the explicit self-test
manifest and run the combined CI/Panel Python suites. Workflow, actual catalog,
runner, CI verdict, pins, cache, timeouts and coverage policy are unchanged.

## Evidence boundaries

All job/API metadata, observations and durations here are inert fixtures, not
independently authenticated GitHub results or uploader proof. A successful
receipt and matching ZIP digest do not establish that actual checks ran. No
live requests, credentials, Actions dispatch/upload, case execution, PostgreSQL,
A2 process, mutation runner, production deployment, merge or release occurred.
The public drafts' full hosted Panel CI remains incomplete. Actual workflow
integration would still require authenticated current context/jobs/artifacts,
a mandatory real baseline, isolated group resources and successful exact-tree
acceptance before changing a required gate.
