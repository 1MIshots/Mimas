# Independent review: disposable combined CI candidate

Date: 2026-12-30. This is a local compatibility review, not a merge, hosted CI
result, A2 acceptance, release approval, or change to either sibling's workflow.
Only this report is proposed for publication. The combined code and test edits
below remain disposable and local.

## Exact inputs and conflict

| Input | Commit |
|---|---|
| PR #131 | `e4d1903468a661add7aed1849815e324d8fd7873` |
| PR #132 | `b88d06111f7ca24b855d0ebd1d2941e51504df94` |
| Verified merge base | `0a17c6db138cb619c261c3395a5d95823a3157b3` |

An independent `git merge --no-commit --no-ff` of those exact heads found one
content conflict, in `.github/workflows/ci.yml`. Thus a clean textual merge is
**not** established. The conflict's three blob identities were:

- base: `3976c25979f20be9930fa0ddcf79828cb8de0c7e`;
- #131: `847d339e221e9c9cf124fb14f308cc10d05974ad`;
- #132: `0d9438952a14f1343c2bd3ec0e3775506af3f215`.

The independently selected local resolution is exactly #131's complete
workflow, replacing its single ordinary Panel Go-test command with
`python3 .github/ci/panel_tests.py`. All other workflow bytes remain unchanged.
That keeps direct preferred-Go verification, whole-schema isolation, and the
single guarded JSON archive-test pipeline. The independently resolved tree,
`bd0f3bdb32179380e8e9591ab031f0fb0f761011`, matches the executor's tree.

## Reproduced incompatibilities and strict local correction

With that workflow and the unchanged sibling tests, targeted execution produced
**two failures and one error across 41 tests**:

1. #131 `test_go_setup_workflow_independent.py` still requires the replaced
   ordinary Go-test command.
2. #132 `test_panel_tests.py` still requires the unguarded verbose E2E command.
3. #132 `test_panel_tests_independent.py` splits on the old E2E step name and
   requires the old unguarded command; the new name causes the split error.

The local candidate changes only those three test modules. They now require
exactly one isolation entry point and the intended guarded E2E pipeline, its
current step name, `pipefail`, and `PIPESTATUS` handling. The former unguarded
command is explicitly absent. They do **not** accept either the old or the new
behavior. The independent E2E assertion also requires the exact expression that
preserves Go's exit code when both Go and its checker fail.

Those three local corrections produce tree
`ea35855f94bb50ad629b2aa7b9c1b6e98826de4e`; the targeted 41 tests then pass.
Neither this report nor either remote sibling installs these combined edits.

## Independent probes

Fourteen separate disposable probes passed. They use YAML inspection, real
extracted Bash entry points, the real Python helper/checker, and fake Go
responses only. No Go package tests, database, network request, or mutation
runner was executed by these probes.

The probes verify:

- exact workflow-byte equality to #131 plus the one ordinary-command change;
- all other jobs, triggers, concurrency, and registration are unchanged;
- the unique ordering of the Go gate, PG setup, ordinary tests, guarded E2E,
  and the existing mutation step;
- unchanged 30-minute cap, mandatory database configuration, exact action pin,
  `go-version-file`, cleared inherited toolchain setting, and cache-off input;
- byte identity of #132's isolation helper and #131's JSON checker;
- byte identity of the fail-closed verdict shared by both siblings and its
  complete `always()` job dependency set;
- the actual ordinary Bash entry point calls schema alone and then all other
  listed non-E2E packages with the original race/count/verbosity flags;
- schema failure remains red after the remainder is attempted, and duplicate
  inventory refuses before any test command;
- the actual guarded E2E Bash accepts both complete named synthetic tests,
  rejects a missing test or truncated package, preserves Go exit code 7 even
  when the JSON checker passes, and preserves Go exit code 9 when both fail.

Three additional negative **data-only** controls were refused: an inert
ordinary command, an inert command without JSON guarding, and missing required
DB metadata. They are synthetic dictionaries inspected by assertions, not
modified workflow executions or security mutations.

## Shared fixture correction and combined checks

The missing-`go.mod` fixture problem is independent of these three assertion
collisions. Its implementation commit is
`bff0a610cec17d10655189fb34ae241011e6785e`. Applying it locally adds the shared
allowlisted `fixture_copy.prepare_fixture` path and copies the real module file.

The resulting intermediate candidate tree was
`ee7f2cd11f825a3dc7e253112e6e3771b3353a6d`. Its ordinary source and copied
baseline discoveries both passed 159 tests. The independent fixture test/report
commit, `0206cad7cf51b1d2438c26c88e4788ce4fedb134`, was then applied locally.
The final candidate tree is
`f3bfdb4290d85725cd41a5768c8e7bc472fa7637`, independently identical to the
executor's final tree. Independent execution on this final tree passed:

| Check | Result |
|---|---|
| Ordinary CI Python discovery | 167 tests PASS |
| Explicit Panel Python self-test entry point | 365 tests PASS |
| Actual shared-helper-prepared, unmodified CI baseline | 167 tests PASS |
| Copied `go.mod` bytes compared with source | identical |
| Independent probes above | 14 tests PASS |
| Markdown checking | 195 files, zero problems |
| Diff checking | PASS |

The copied-baseline check called the actual shared fixture-preparation helper
with the combined tree as its source and ran normal `unittest discover` in the
result. It did not import or call a mutation runner's main or execute a case.
The familiar `a.md`/`gone.md` diagnostic and interrupted fake Go message are
expected negative test output; the ordinary suite's final result is PASS.

## Limits and next integration boundary

This evidence concerns Python CI compatibility and inert orchestration only.
It does not establish a Go build, real schema/backup/E2E execution, native UI
behavior, actual setup-go/cache behavior, full mutation coverage, hosted
combined Actions, or an end-to-end live delivery. The earlier hosted #132
archive/isolation results remain evidence for that sibling's exact head, not
for this combined candidate. The earlier #131 setup candidate was skipped by
Actions because the fixture baseline failed; it remains unverified there.

Before any owner-approved integration, resolve the real workflow conflict,
retain all three intended behaviors and strict combined assertions, include
the fixture correction, and obtain a fresh exact-tree run. Main and remote
sibling workflows were not merged or changed by this review. A passing
synthetic candidate is not approval to release or relax a gate.
