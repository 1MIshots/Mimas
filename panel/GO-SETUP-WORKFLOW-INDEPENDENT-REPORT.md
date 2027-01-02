# Independent review: Panel preferred-toolchain setup

Date: 2026-12-29. Original PR #131 head:
`17d9c03601cd226a6577cd0122b0745d78f09166`.

## Result and boundary

The narrow Panel-only setup candidate passes independent static review and
local Bash-entry-point checks. It does **not** establish a successful hosted
setup, a cache repair, a faster Panel job, or a full CI pass. No Actions run was
manually dispatched, no upstream action bundle was executed, and no mutation
runner was invoked during this review.

The workflow diff changes only the Panel setup step and inserts its immediate
validation step. The existing job condition, Ubuntu runner, 30-minute cap,
PostgreSQL service/tools, required-database flags, ordinary tests, guarded A2
E2E, mutation selection, concurrency and final verdict remain unchanged. Other
setup-go invocations are not upgraded. `go.mod` still declares minimum 1.27.0
and preferred toolchain 1.27.4; no second version literal is added to Panel.

## Independently inspected upstream inputs

The official tag lookup resolved `refs/tags/v6.5.0` to
`924ae3a1cded613372ab5595356fb5720e22ba16`. The
[release page](https://github.com/actions/setup-go/releases/tag/v6.5.0) displays
GitHub's verified signature for that commit; this is not a separate local GPG
verification. The review downloaded and read these exact pinned files without
executing them:

- [action.yml](https://github.com/actions/setup-go/blob/924ae3a1cded613372ab5595356fb5720e22ba16/action.yml):
  Node 24, `dist/setup/index.js` entry point, cache defaults true; only
  `go-version` and `cache-hit` outputs, no installation-root output.
- [src/main.ts](https://github.com/actions/setup-go/blob/924ae3a1cded613372ab5595356fb5720e22ba16/src/main.ts):
  resolves the version input before setting `GOTOOLCHAIN=local`, which is then
  exported for subsequent steps.
- [src/installer.ts](https://github.com/actions/setup-go/blob/924ae3a1cded613372ab5595356fb5720e22ba16/src/installer.ts):
  prefers the `toolchain` directive except when the input environment already
  has `GOTOOLCHAIN=local`; then it uses the minimum `go` directive.
- [dist/setup/index.js](https://github.com/actions/setup-go/blob/924ae3a1cded613372ab5595356fb5720e22ba16/dist/setup/index.js):
  the shipped JavaScript contains the same resolution-before-local ordering
  and parser fallback, rather than relying only on TypeScript source.

The [pinned README](https://github.com/actions/setup-go/blob/924ae3a1cded613372ab5595356fb5720e22ba16/README.md)
requires runner 2.327.1 or later. The previous observed runner 2.338.2 meets
that requirement, but a future run's actual environment still needs checking.
File SHA-256 observations below are reproducibility checks, not independent
proofs of origin:

| Exact pinned file | SHA-256 |
|---|---|
| `action.yml` | `cbfae748992b96b9a1bfa3f1679d17c898c78375aad8a0d0184820683c82c482` |
| `src/main.ts` | `df89e259ac425530b95eafa4534426558978ac5b5234af0b0da5bb3740f56fbd` |
| `src/installer.ts` | `4fb559dc113482ee7f7ba248f56ba5992219b804df7d8324197789f35e3af58f` |
| `dist/setup/index.js` | `67a5bacd381cf1b90fd8490e32aa40092094176db43e75493164941a6a072446` |

## Gate behavior and independent checks

The setup step clears inherited `local` only for action input resolution. The
following Bash gate separately requires effective `GOTOOLCHAIN=local`, a
nonempty action version output, the exact versioned runner-toolcache binary
in `PATH`, and matching effective `GOROOT`/`GOVERSION`. It then invokes the
existing sterile local snapshot checker against the current `go.mod`.
Standalone assignments retain a nonzero `go env` exit, even if its output
looks valid. The sterile explicit-binary probe alone would not have proved
that later unqualified `go` commands select that binary; the PATH and
effective-environment checks are therefore separate.

`test_go_setup_workflow_independent.py` runs **11 independent tests**. It
extracts the actual gate from the workflow and executes it against inert local
Go-shaped programs, which answer only version/environment queries. Cases
include direct preferred success, missing output, wrong switch policy,
alternative PATH tool, minimum/preferred mismatch, action/environment version
mismatch, valid-looking output with failing `go env` status, noncanonical
symlink root, changed module preference, pin/options and preserved downstream
steps. All passed. These fakes do not execute Go builds or access a network.

The actual extracted Bash gate also passed once against the previously
verified Go 1.27.4 distribution, hard-linked into a canonical temporary
runner-toolcache-shaped layout. Its snapshot reported preferred 1.27.4,
minimum 1.27.0, local switching and the expected direct root. This was an
ordinary local version/environment probe, **not** setup-go installation, a
real runner cache restore, or evidence that the action has already run.

Commands:

```sh
python3 -m unittest discover -s .github/ci -p 'test_go_setup_workflow_independent.py' -v
```

## What the next natural hosted run must establish

Observe actual selected version/root, setup and test durations, job wall time
and total runner-minutes separately. Cache is explicitly off for this
controlled candidate and may increase download/build time. Do not infer the
cause of previous cancellations from cache-collision warnings or count a
partial mutation log as a full pass. Preserve selective PR behavior and exact
required outcomes; no branch protection or account setting was changed.
