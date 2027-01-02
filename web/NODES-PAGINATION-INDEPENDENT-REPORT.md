# Independent read-only Nodes pagination review

Date: 2027-01-02. Starting draft #131 head:
`79da57c42c5f6648df23bbea6515f6c8b3a58fb8`.
Reviewed executor commit: `8c71af5edc253434cbe091136efd224e138caa1d`.
The independently checked `web/src/nodes.tsx` SHA-256 is
`eeac26dc00f79a6d7f51b9c9b6fd3986c4c21da3f35b77b3d34140dd18ad4109`.

## Independent reproduction and review

The original list accepted results from obsolete first-page and next-page
reads into the current rows and cursor. Its “Show more” control also allowed
repeat reads with one cursor. These are ordinary read-only UI races, not
changes to server permissions, data or node operations.

The independent test module uses its own synthetic node/page builders and
controlled promises. The first case follows the real `App` sign-in/menu
entry into Nodes. The others render the real `NodesScreen` in the same
language context to isolate response ordering, including React StrictMode's
initial effect cleanup as used by `main.tsx`. API reads are mocked; sign-in
uses the existing fake panel, not a real account or remote request.

| Independent scenario | Original exact source | Executor candidate |
| --- | --- | --- |
| App → Nodes, repeated next-page click sends one request, native button disabled | FAIL | PASS |
| Late next-page success cannot append old rows or replace the refreshed cursor/CA | FAIL | PASS |
| Late next-page error cannot overlay a fresh list | FAIL | PASS |
| Older first-page response cannot overwrite a newer refresh | FAIL | PASS |
| Current next-page failure retains rows and retries the same cursor once | PASS | PASS |
| Refresh after current pagination error can display an honest empty list | PASS | PASS |
| Old completion cannot unlock a newer pending next-page request | FAIL | PASS |
| StrictMode's first read cannot overwrite its second read | FAIL | PASS |

On the exact original product source, these eight tests produced **6 FAIL,
2 PASS** at the intended UI assertions. With the executor's product source,
the same unmodified tests produced **8 PASS**. No mutant was authored or
executed. Source review confirms synchronous generation invalidation at
refresh, guards on first-page/more success and error, a per-request busy
marker and a native disabled button. Unmount invalidates the generation.
A stale request's `finally` cannot unlock a newer one. Existing current-page
failure/retry and empty-state behavior are retained rather than suppressed.

## Narrow scope and verification

Only the NodesScreen list logic changed. The shared `usePaged`, node card,
recovery UI/actions, role conditions and all server mutations are unchanged.
Other lists still using the shared helper are not claimed fixed by this work.
Already started requests are not aborted; stale UI results are ignored.

The official Node 26.13.1 Linux x64 archive was independently verified against
the matching `nodejs.org` SHASUMS256 entry:
`5c063e46bab0fbc1c17cc445d7ff129cbdcd0471be6ed83b6ab864f8143bc864`.
The existing lockfile was installed with `npm ci --ignore-scripts --no-audit
--no-fund` and a disposable writable cache; no dependencies were changed.

Commands run on the exact candidate plus independent tests:

```sh
npm test -- --run src/nodes-pagination-independent.test.tsx
npm test
npm run typecheck
npm run build
python3 .github/ci/check_docs.py --all
git diff --check 79da57c42c5f6648df23bbea6515f6c8b3a58fb8
```

Final verification after the timing pair released the shared-host window:
**11 files / 115 UI tests PASS** (4.68s test-run wall), including the eight
independent tests and the executor's two. Typecheck and Vite production build
PASS on pinned Node; **183 tracked Markdown files, 0 problems** and diff-check
PASS. These are local results, not an Actions performance estimate. Generated
embed assets are ignored and are not part of this source commit.

No native browser, NVDA speech, manual R22/WCAG acceptance, production panel,
real node, user data or Telegram was exercised. The full `web/check.sh`,
mutation harnesses, Go embedding/build and real Actions were not run. A
component suite and Vite build are not full hosted CI or release acceptance.
This reviewer commits only the independent tests and this report; the
executor owns the product correction and its two tests.
