# CI sibling compatibility rehearsal — 2026-12-30

## Scope and exact inputs

This is a **disposable local Python compatibility rehearsal**, not a merge,
release, hosted workflow pass, or full application test. The report is the only
file offered for publication; the combined workflow and assertion adjustments
remain local. No production service, database, Telegram, security mutation case,
mutation runner, or GitHub Actions dispatch was run.

| Input | Exact commit |
|---|---|
| [Draft #131](https://github.com/1MIshots/Mimas/pull/131) | `e4d1903468a661add7aed1849815e324d8fd7873` |
| [Draft #132](https://github.com/1MIshots/Mimas/pull/132) | `b88d06111f7ca24b855d0ebd1d2941e51504df94` |
| Verified common base (#129) | `0a17c6db138cb619c261c3395a5d95823a3157b3` |

## Actual merge result and narrow local resolution

An ordinary local `git merge --no-commit --no-ff` produced one content conflict,
in `.github/workflows/ci.yml`. Thus this was not a clean automatic merge.
The workflow index stages were:

- base: `3976c25979f20be9930fa0ddcf79828cb8de0c7e`;
- #131: `847d339e221e9c9cf124fb14f308cc10d05974ad`;
- #132: `0d9438952a14f1343c2bd3ec0e3775506af3f215`.

The local resolution used the exact #131 workflow and replaced **only** its
ordinary Panel Go-test command with `python3 .github/ci/panel_tests.py`, the
command from #132. This preserved all three intended behaviors:

1. #131's pinned direct preferred-Go setup and immediate verification gate;
2. #132's schema-alone then remaining-package dispatch, mandatory database and
   `-race -count=1 -v` contract;
3. #131's single guarded JSON E2E run, both mandatory archive-test evidence and
   Go/checker exit-status preservation.

No new jobs, timeout changes, optional skip, or either-form compatibility was
introduced. The resolved workflow SHA-256 is
`aa6dca3286ee8f456462cf3708ec8dd7d2d4ade5d84b32b80c6479ffdb5f45c2`.

The local resolved merge tree was
`bd0f3bdb32179380e8e9591ab031f0fb0f761011` (local commit
`f811f87a60080c83f80a1b76052876a61c5a5c62`). These local objects are not remote
repository refs or approved integration commits.

## Reproduced assertion incompatibility

The three relevant test modules ran 41 tests on that resolved workflow:
**2 failures + 1 error**, not a pass.

- #131 `test_go_setup_workflow_independent.py` still required the old ordinary
  `go test ... $(go list ...)` command instead of the isolation entry point.
- #132 `test_panel_tests.py` still required the old unguarded verbose E2E command.
- #132 `test_panel_tests_independent.py` split on the old E2E step name and then
  required its old command; the split raised `ValueError` first.

This is separate from the missing-`go.mod` prepared-fixture error observed in
[#131's 29 December Changes job](https://github.com/1MIshots/Mimas/actions/runs/52476386730/job/162340047161).

Only on the disposable combined candidate, the three assertion sites were
updated to require the intended **combined** form: one isolation entry point,
no old ordinary command, the exact guarded JSON E2E pipeline, its new step name,
`pipefail` and `PIPESTATUS` handling. The independent E2E assertion also requires
the exact exit-status preservation expression. The checks do not accept either
old or new behavior interchangeably.

That assertion-only local tree was
`ea35855f94bb50ad629b2aa7b9c1b6e98826de4e` (local commit
`b6b1f4968e16c7423a1e42d130cd172969d9777b`).

## Local verification

| Check | Result |
|---|---|
| Three affected modules before assertion adjustment | 41 tests; 2 FAIL + 1 ERROR |
| Same modules after strict adjustment | 41 PASS |
| Full combined CI Python discovery | 152 PASS |
| Explicit Panel Python self-test entry point | 365 PASS |
| Markdown check of combined candidate | 193 files, 0 problems |
| `git diff --check` | PASS |

### Exact prepared-fixture follow-up

The separate narrow fixture correction was applied locally from executor commit
`bff0a610cec17d10655189fb34ae241011e6785e` and independent tests/report commit
`0206cad7cf51b1d2438c26c88e4788ce4fedb134`. The shared
`fixture_copy.prepare_fixture(target, ROOT)` copied the fixed allowlisted inputs
and the real `go.mod`; its bytes were compared with the candidate's source.
Neither the runner's `main` nor any mutation case was imported or invoked.

The final disposable candidate tree, including these fixture commits and the
three strict assertion corrections, is
`f3bfdb4290d85725cd41a5768c8e7bc472fa7637` (local commit
`81297e62977f838919dc2c7b3e1dc5a2175d65b0`). The workflow bytes are unchanged
from the resolution above. Final verification:

| Check | Result |
|---|---|
| Full combined CI Python discovery in source tree | 167 PASS |
| Full unmodified CI discovery in a fresh helper-prepared copy | 167 PASS |
| Exact copied `go.mod` bytes | MATCH |
| Explicit Panel Python self-tests | 365 PASS |
| Markdown check of final combined candidate | 195 files, 0 problems |
| `git diff --check` | PASS |

The `a.md: gone.md` diagnostic from a nested documentation unit fixture is an
expected negative example, not a document-check failure; both full discoveries
finish `OK`. The prepared baseline is ordinary unchanged test discovery, not a
mutation run.

## Integration boundary

A future approved integration must deliberately resolve the workflow and these
three assertion sites together, retain the fixture repair, and verify a fresh
exact tree. Passing Python checks does not prove actual setup-go execution,
PostgreSQL package isolation, full archive behavior, complete mutation coverage,
or a release. Existing hosted results remain evidence for their exact sibling
heads only. No remote merge or main change is authorized by this rehearsal.
