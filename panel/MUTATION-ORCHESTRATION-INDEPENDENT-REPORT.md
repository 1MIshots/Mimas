# Independent inert orchestration review

Date: 2027-01-01. Starting branch: `codex/a2-focus-ci-followup`, exact
`76d98f7f4757f844849005046c0d331e6947191d`.
Reviewed implementation commits: `b0e988c63629a0b4c17e7ff392f91be247b61a56`
and `15b174096dd1f6b873332f92530ae26af2d8cba0`.

## Result and scope

The independent reviewer added 23 tests in
`test_mutation_orchestration_independent.py`. Combined with the executor's
18 tests, all 41 passed through the public Python entry point and CLI.
The checks use an independently constructed clean, tiny Git repository
containing four harmless literal names. Its source ends in a raising sentinel:
it is read as syntax/data, never imported or executed.

The local rehearsal calls the existing producer for each assigned group and
passes its ZIP bytes and selected listing digest through the existing bounded
collector. One separately assigned ordinary PostgreSQL/A2 baseline is required
before those group observations can close the local fixture. Group receipts
cannot replace that baseline. This is not a new live Actions gate or proof that
any real case, job, uploader or baseline ran.

## Independent probes

- Missing baseline or failed, cancelled, skipped, pending baseline stops before
  receipt production. Each of `postgresql`, `TestA2Lifecycle`, and
  `TestRecoveryFromTheSameBackupTwice` is required exactly once in order.
- Repeated assignments or observations, wrong job, plan, run/attempt, tested
  tree, and independently supplied API head are refused. Workspace/database
  labels and job IDs must differ for baseline and all groups.
- Missing, failed, cancelled, skipped, partial and duplicate-case group inputs
  are refused. Deliberately corrupted inert producer ZIP bytes fail through the
  real collector, not a stand-in audit.
- Active grouped Panel requires the explicit `local-groups` placeholder.
  The function does not mutate the caller's fixture into a success claim.
  An observation cannot narrow the separately trusted planner.
- The unchanged repository-adjacent `.github/ci/verdict.py` still rejects a
  failed plan, missing/unknown unrelated job, or unplanned running job even
  when the group audit itself is complete. Its path is fixed in the tool;
  it is not taken from the tiny fixture checkout.
- Mutation-specific `all` retains four names with either global full flag.
  Changed selection and an empty selection retain the mandatory baseline and
  a successful group, including the zero-case group.
- Docs-only planned Panel skip does not invent a baseline/group. Non-PR push,
  manual and conservative other-event paths retain `legacy-all` and the old
  Panel result; failed/cancelled/skipped required Panel does not pass.
- Public CLI output roundtrips the fixture. Refusals emit one sanitized error
  without echoing the injected canary. Dirty checkout is refused.

## Issues found and corrected

The initial draft compared baseline identities only with Python equality.
Integer-valued floating-point `run_id` and `run_attempt` then compared equal to
integer expectations. The independent regression failed both subcases before
strict `receipts.identity` validation was added; it passes on the reviewed
candidate.

A second independent CLI regression supplied two `job_id` keys in an assignment
record. Plain list parsing silently accepted the final key and returned zero.
The reviewed follow-up uses the existing strict JSON parser around list input;
the same CLI now returns the sanitized refusal with no result output.
These are local draft contract corrections, not findings about deployed code.

## Verification

```text
PYTHONPATH=panel python3 -m unittest -v \
  test_mutation_orchestration test_mutation_orchestration_independent
Ran 41 tests in 12.679s
OK
```

Independent-only final run: 23 tests in 5.567s, all passed. Parent integration
must explicitly register both new modules in the existing self-test manifests
and rerun the combined suites; this independent commit does not edit manifests.

## Timing and remaining boundaries

The tiny sample declares baseline phases of 26 ms and group phases of 36 and
46 ms. The model correctly reports a 72 ms critical path (baseline plus the
longest group) separately from 108 summed runner-ms. All four phase names
(setup, work, upload, cleanup) remain separate. Those numbers are deliberately
synthetic scheduling inputs, not measured Actions performance. The tool's
separate elapsed value measures only the local fixture evaluation.

Workspace/database values are distinct validated labels, not provisioned
resources. Observations, API-shaped listings and receipts here are synthetic;
trusted context/assignments/selector and the fixture do not authenticate real
GitHub executions or uploaders. There is no live API, external network,
credential, PostgreSQL, Go, production worker, expensive source runner, or
actual mutation execution. No workflow, time limit, case catalog, existing CI
verdict, branch protection, main ref, deployment or release was changed.
The full hosted Panel CI remains incomplete; this rehearsal does not fix that
by declaring it passed or predicting a shard count/speedup.
