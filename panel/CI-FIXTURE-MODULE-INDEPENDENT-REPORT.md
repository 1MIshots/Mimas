# CI fixture: independent module-input review

## Scope and exact inputs

Reviewed the narrow correction against sibling draft #131 at
`e4d1903468a661add7aed1849815e324d8fd7873`. Executor source commit:
`bff0a610cec17d10655189fb34ae241011e6785e`.
The shared `prepare_fixture` copies the prior eight named inputs plus the
actual `go.mod`; it does not construct module versions, copy the entire
checkout, or execute a command. Its call precedes the existing unchanged
baseline in the runner. No workflow, setup pin, cache policy, timeout, Go
source, protection assertion, or mutation catalogue was changed.

This review used only disposable local files and ordinary Python tests.
It did **not** invoke the mutation runner's `main`, execute a case, run Go,
make a request with credentials, or dispatch Actions.

## Reproduction before the correction

To exercise the exact original preparation without executing a mutation case,
I parsed the original runner and compiled **only** its existing `for part`
copy-loop AST. Its inputs and `shutil` operations were unchanged. In a fresh
empty temporary target, that loop omitted `go.mod`. Running the original
unmodified CI discovery there produced:

- 122 tests, exit 1, exactly one error;
- `test_single_version_source_and_project_cap_unchanged` failed reading the
  missing temporary `go.mod` with `FileNotFoundError`.

This independently matches the hosted symptom. It is not a failure of the
pinned Go action: the preparation and tests never execute that action.

## Independent regression checks

Eight tests in
[the independent module](../.github/ci/test_fixture_copy_independent.py)
exercise:

1. Exact top-level scope, preserving arbitrary module bytes and source bytes;
   unrelated root files/directories are not copied.
2. A missing required module raises instead of creating a successful fixture.
3. A missing prior required input still raises.
4. Nested `node_modules` remain excluded; adjacent fixture data remain present.
5. An explicit synthetic source root cannot silently select the real checkout.
6. The actual shared helper prepares a fixture whose unchanged existing
   11-test Go-workflow suite passes. Removing only its copied module data
   restores the original error and nonzero exit; the source module hash is
   unchanged throughout.
7. Making only the prepared module path a directory also fails that existing
   suite, rather than passing a version-source check.
8. The runner AST calls the shared helper exactly once with the temporary
   target and actual root before executing its existing baseline.

Nested automated checks select **only** the existing Go-workflow test module.
They never discover their own fixture tests, so there is no recursive
full-baseline execution. A separate manual unchanged full discovery below
validates the complete prepared fixture, including the new fixture tests.

## Results

On the combined implementation plus independent tests, local Dot Cloud:

| Check | Result |
|---|---|
| Independent regression module | 8/8 PASS |
| Actual helper-prepared, unmodified full CI discovery | 137/137 PASS |
| Full CI discovery in source checkout | 137/137 PASS |
| Explicit Panel Python self-tests | 365/365 PASS |
| Markdown and `git diff --check` | PASS |

The `a.md: gone.md` diagnostic printed inside the documentation unit fixture
is its expected negative example; both CI discoveries finish `OK`. The
repository-wide document check is separate and passes.

## Limits

No hosted rerun, action setup, cache restoration, Panel Go/database suite,
actual mutation case, or sibling combined-tree integration ran in this review.
The next natural hosted run must demonstrate the corrected Changes job before
claiming that its downstream Go setup or full CI passes. The previously
cancelled all-mode runs remain incomplete evidence.
