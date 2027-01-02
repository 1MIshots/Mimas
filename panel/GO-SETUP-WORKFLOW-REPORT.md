# Panel Go setup: bounded workflow candidate

Date: 2026-12-29. Base: #131 `17d9c03601cd226a6577cd0122b0745d78f09166`.
This is a draft branch change, not a release or `main` integration.

## Change

Only the existing Panel setup is pinned to official setup-go v6.5.0 commit
`924ae3a1cded613372ab5595356fb5720e22ba16`, initially with `cache: false`.
`go-version-file: go.mod` keeps the only preferred-version source. The module
still declares minimum 1.27.0 and toolchain go1.27.4; its bytes are unchanged.
Other setup actions, jobs, the 30-minute cap, package commands, race/count flags,
mandatory PostgreSQL, A2 archive gate, selection, concurrency and `ci-result`
remain unchanged. No actual security mutants or manual Actions dispatch ran.

The setup step clears inherited `GOTOOLCHAIN` just for version resolution.
The pinned parser falls back to the minimum when the inherited value is local;
its entry point resolves first, then sets local for its own and later Go calls.
The following Bash gate requires actual effective local mode, a nonempty action
version output, and exact PATH binary under the runner tool cache's version/x64
root. It checks successful effective `go env` results before the existing
sterile snapshot verifies direct canonical binary/root and preferred version.
A probe failure remains a failed job; a valid-looking stdout with nonzero
`go env` status is not accepted. The fixed path is intentionally Linux x64,
matching this existing `ubuntu-24.04` job, not a general platform selector.

## Upstream verification

Read only; downloaded source/bundle were not executed. The
[official release](https://github.com/actions/setup-go/releases/tag/v6.5.0)
links this signed commit. Its [action.yml](https://github.com/actions/setup-go/blob/924ae3a1cded613372ab5595356fb5720e22ba16/action.yml)
uses node24 and `dist/setup/index.js`. Source and that bundle both contain
resolve-before-local and the local-mode parser fallback described above.
[README at the pin](https://github.com/actions/setup-go/blob/924ae3a1cded613372ab5595356fb5720e22ba16/README.md)
requires runner >=2.327.1; the previous hosted Panel log reports 2.338.2.
The next hosted run still needs to confirm compatibility on its actual runner.

Downloaded SHA-256 values:

| File at the pin | SHA-256 |
|---|---|
| `action.yml` | `cbfae748992b96b9a1bfa3f1679d17c898c78375aad8a0d0184820683c82c482` |
| `src/main.ts` | `df89e259ac425530b95eafa4534426558978ac5b5234af0b0da5bb3740f56fbd` |
| `src/installer.ts` | `4fb559dc113482ee7f7ba248f56ba5992219b804df7d8324197789f35e3af58f` |
| `dist/setup/index.js` | `67a5bacd381cf1b90fd8490e32aa40092094176db43e75493164941a6a072446` |

Cache false disables module/build restore and post-save, not the action's Go
distribution tool cache. If later restored, choose cache dependency inputs
explicitly: this release's default uses go.mod rather than go.sum.

## Verification

- 11 new tests execute the actual extracted Bash gate using inert Go/Python
  executables. They verify version-output root binding, effective local policy,
  missing outputs/cache, PATH mismatch, effective root/version disagreement,
  nonzero Go env despite matching stdout, and snapshot failure propagation.
- The actual extracted gate also passed with the verified local Go1.27.4
  distribution hard-linked into a temporary canonical tool-cache-shaped root.
  It returned the unchanged module SHA-256
  `db3a126369b4076ada7b25932dfb9b6c4a481d0c869794e0649b70238f0eceac`,
  preferred1.27.4/minimum1.27.0, local mode and the direct root. Fixture removed.
  This models the post-setup environment; it does not execute setup-go or restore
  an Actions cache and does not prove upstream distribution provenance.
- Full local CI Python discovery: 111 tests PASS (100 existing + 11 new).
  All 166 tracked Markdown files passed checks, workflow YAML parsed (11 jobs),
  and `git diff --check` passed. The nested missing-document output is an
  intentional existing CI checker fixture; the actual repository has 0 problems.

## Hosted evidence and limits

The [previous Panel run](https://github.com/1MIshots/Mimas/actions/runs/52251027707/job/161583231913)
passed both mandatory A2 archive tests, then cancelled after 408/1,118 logged
CAUGHT entries, without a final summary; aggregate failed. Its setup-go v5 log
shows minimum1.27.0, an automatic go1.27.4 module download and tar File exists
collisions. This is observation, not an established cancellation cause.

No new hosted result is claimed here. Cache off can make cold dependency/build
time worse. On the next natural run record setup/test phases, wall time and
aggregate runner-minutes separately; do not infer full-suite acceleration or
coverage from this local gate. Full mutation execution, native accessibility,
A2 acceptance, release and optional live delivery remain separate evidence.
The runbook now labels old private/quota advice as historical; public-standard
compute availability does not establish current branch-protection settings.
