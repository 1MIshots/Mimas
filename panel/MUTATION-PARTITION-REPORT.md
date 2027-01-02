# Local mutation partition planner

Date: 2026-12-26. Base: draft PR #131 at
`75b72dbac3ff73265661c041921b3f6ff681b5f8`.

## Delivered

`mutation_partition.py` turns a verified expected name manifest into balanced,
contiguous source-order groups. Each name appears exactly once. Stable names
are `group-001` through `group-128`; the explicit bound is an integer from 1
to 128, defaults to 1, and never creates more groups than selected cases.
This bounds cardinality, not duration or Actions cost. It does not choose an
operational worker count or claim that a particular count will finish CI.

The candidate manifest must exactly match an independently supplied expected
manifest, including source digest, order, scope and source count. The planner
then produces the existing `mutation_receipts.build_plan` shape, including its
identity and content binding. Foreign, missing, reordered or self-consistently
narrowed candidate inputs fail before group creation.

The optional local dispatcher returns one of three advisory paths:

| Path | Meaning |
| --- | --- |
| `grouped-pr` | PR Panel work with the unchanged receipt-plan contract |
| `planned-skip` | Existing PR plan did not require Panel; no invented groups |
| `legacy-all` | Non-PR event keeps the existing full/all path, not a PR receipt plan |

Both `full=true, mutations=all` and `full=false, mutations=all` retain every
manifest name. A changed selector may retain its selected subset or fall back
to all. A zero-case changed selection still requires one empty group's
successful completion; it does not mean that a planned Panel job may skip.
Unrelated planner outputs are copied unchanged. Push to main, push of a `v*`
tag and `workflow_dispatch` retain the existing full/all path. No PR head,
base or merge-tree fields are fabricated for those events. Unknown non-PR
events also require that conservative full/all path, like the existing
classifier.

## Trust boundary and invocation

`expected_manifest(source, chosen)` reads the source's existing data-only
catalogue through the existing AST planner; it does not import or run the
mutation runner. `source` must come from the verified checkout, and `chosen`
must be independently obtained from the existing trusted selector. `None`
means all, including a conservative selector fallback; `[]` is the distinct
empty changed selection.

The CLI accepts `--event`, `--planner`, `--manifest`, `--source`, `--identity`
and `--max-groups`. A changed plan requires an explicit `--selection` JSON
list or `null`. The CLI derives the expectation from the source and selection
before comparing the candidate manifest. All-mode refuses a narrowing
selection. Skipped and legacy paths consume no PR manifest, source, selector
or identity arguments. Input errors exit 2 without echoing paths or content.

**A hash does not establish provenance.** This pure local adapter does not
fetch or verify GitHub metadata, verify checkout SHAs, run `git`, run the Go
selector, or authenticate a supplied source/selection file. An independent
trusted caller must establish those facts before invoking it. Passing the
same untrusted artifact as candidate and expectation is not verification.
The downstream metadata adapter must additionally enforce current-attempt
jobs, exact per-group artifacts and successful outcomes.

## Verification

Only inert temporary catalogues and synthetic planner/log fixtures were
used. `python3 -m unittest discover -s panel -p test_mutation_partition.py -v`
passed **29 tests**, with no failures or skips. Checks include:

- exact-once, order, deterministic digest and balanced partitions across
  empty, singleton, 127/128/129 and larger synthetic inventories;
- strict bounds and rejection of booleans, floats, strings and out-of-range
  limits;
- both real classifier all-mode combinations, changed subset/fallback,
  docs-only planned skip, and main/tag/manual event plans;
- source digest mismatch, candidate narrowing and malformed/duplicate JSON;
- zero-case completion and refusal of skipped/failed group outcomes;
- ordinary receipt audit compatibility and swapped group logs failing;
- CLI entry points and no import/execution of the synthetic runner source.

`git diff --check` passes. These tests do not execute any real security
mutants, Go tests, database, network call or Actions job. The root integration
must add the new suite to the explicit self-test manifest and run the combined
Python suites before publication.

## Not enabled

No workflow, existing selector, receipt validator, CI aggregate verdict,
timeout, job gate, database directory or runner is changed here. The dispatch
result is advisory local planning, not an already integrated CI branch.
No Actions matrix is enabled, no new job cost is introduced, and no existing
case is dropped. Existing hosted Panel runs remain incomplete unless new
hosted evidence proves otherwise. This change is neither a full mutation
coverage result nor release acceptance.
