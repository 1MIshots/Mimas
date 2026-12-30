# CI fixture: preserve the actual module version source

Date: 2026-12-30. Starting tree: PR #131 at
`e4d1903468a661add7aed1849815e324d8fd7873`.

## Observed failure

[Hosted Changes job 162340047161](https://github.com/1MIshots/Mimas/actions/runs/52476386730/job/162340047161)
passed 122 CI and 365 Panel Python tests in the original checkout, then failed
its first **unmodified** disposable baseline. The new
`test_go_setup_workflow.Wiring.test_single_version_source_and_project_cap_unchanged`
reads the actual root `go.mod`, which the existing fixture did not copy.
The failure was `FileNotFoundError`, not a setup-go execution failure. Panel and
UI were skipped, so that run provides no hosted result for the pinned setup
candidate or its cache policy.

The original inline copy loop was reproduced locally on the exact starting
head, without changing any source in the copied tree. Its full CI discovery
returned 1: 122 tests, one error in the same version-source test, with the
missing temporary `go.mod` path.

## Narrow correction

- Extract the existing fixed copy inputs into
  [fixture_copy.py](../.github/ci/fixture_copy.py), and include the actual root
  `go.mod`. The previous eight inputs and `node_modules` exclusion are retained.
- The existing runner calls `prepare_fixture(target, ROOT)` before reading its
  source/anchor or running the unchanged baseline. The helper only copies files;
  it does not start commands or change source.
- Copy `go.mod` byte for byte. No generated version literal, fallback, skipped
  test, expanded checkout copy, or changed assertion substitutes for it.
- Missing `go.mod` or another required input still raises a filesystem error.
  The caller owns a fresh temporary directory and its cleanup, as before.

The workflow, setup pin, cache policy, timeout, aggregate verdict, test commands,
and existing case catalogue are unchanged. No Go application implementation or
role-policy assertion is changed.

## Local verification

| Check | Result |
|---|---|
| Original inline preparation, full unmodified CI discovery | Expected failure: 122 tests, one missing-module error |
| Seven new ordinary fixture tests | PASS |
| Exact helper-prepared full unmodified CI discovery | 129 tests, PASS |
| Full CI Python discovery in source checkout | 129 tests, PASS |
| Explicit Panel Python self-test entry point | 365 tests, PASS |
| Markdown check after this report | 170 files, zero problems |
| `git diff --check` | PASS |

The new tests exercise the real helper and the existing 11-test Go setup suite
inside an unmodified prepared copy. The positive case reads the identical module;
the negative case removes only that fixture input and observes the original
missing-file error. Synthetic inputs check exact copy scope, non-normalized
module bytes, missing files, and `node_modules` exclusion. The nested automated
check deliberately selects only the existing Go setup test module, avoiding
recursive full discovery; full discovery was separately run once on the prepared
tree. The `a.md` / `gone.md` error printed by CI discovery is an intentional
negative document-check fixture; the suite itself completed successfully.

Source and copied module SHA-256:
`db3a126369b4076ada7b25932dfb9b6c4a481d0c869794e0649b70238f0eceac`.

## Limits

No mutation case, mutation-runner main entry point, Go build, database, network
provider, or live Actions dispatch was executed during this correction. The
ordinary unchanged baseline is the evidence here, not a mutation-coverage result.
A subsequent natural hosted run must demonstrate that Changes passes and the
actual Panel setup gate runs. This fixture fix does not establish a cause for
past Panel cancellations or success of the separate sibling integration tree.
