# Nodes pagination: pending reads and refresh generations

Date: 2027-01-02. Starting draft #131 head:
`79da57c42c5f6648df23bbea6515f6c8b3a58fb8`.

## Reproduced ordinary UI failure

The Nodes list allowed a second “Show more” click while the first next-page
read was still pending. Both requests used the same cursor and each appended
the response, so a normal rapid double click could display duplicate rows.
Separately, refreshing while that page was pending could display the fresh
first page and then append obsolete rows/cursor from the old list. This was
not a server or permission change: the screen accepted responses from two
unrelated reads into the same local list.

Two new tests use the actual `App` entry, synthetic read-only sign-in,
navigation to Nodes and deferred `api.nodes` promises. On the exact original
head both tests fail at the intended assertions: two requests rather than
one, and three table rows rather than the refreshed two (header included).
No actual panel, accounts, node process or remote request is involved.

## Narrow correction

Only the read-only list portion of `web/src/nodes.tsx` changes:

- A synchronous pending-request guard prevents repeated next-page reads even
  before React has rendered the disabled button; the native button is disabled
  while that request is pending.
- Refresh invalidates the current generation immediately, before the next
  effect. A first-page response, next-page response or next-page error only
  applies to its own current generation. Unmount also invalidates it.
- Refresh clears an old pagination error; a current failed next-page request
  keeps the already visible rows and cursor available for a deliberate retry.
- Each request owns its busy marker, so an obsolete request cannot clear the
  busy state of a newer next-page read.

Requests already sent are not cancelled; their obsolete UI results are ignored.
`usePaged`, recovery components, the node card and all mutation/authorization
operations are unchanged. Other lists using the shared helper are outside this
narrow fix and are not claimed corrected here.

## Verification

The pinned `web/.node-version` is 26.13.1. The official Linux x64 archive was
checked against the matching `nodejs.org` SHASUMS256 entry:
`5c063e46bab0fbc1c17cc445d7ff129cbdcd0471be6ed83b6ab864f8143bc864`.
Dependencies were installed from the existing lockfile with scripts disabled
and a disposable cache; no dependency or lockfile change.

| Check | Result |
| --- | --- |
| New `nodes-pagination.test.tsx`, original source | 2 FAIL at expected assertions |
| Same two tests, corrected source | 2 PASS |
| `npm run typecheck` on pinned Node | PASS |
| Complete `npm test` including existing tests | 10 files, 107 tests PASS |
| `npm run build` (Vite production build) | PASS |
| `git diff --check` | PASS |

The built embed output is ignored/generated and is not included in this
source change. The independent reviewer owns separate tests and a report.
Root validates the final combined tree including that independent evidence.
The ordinary UI tests/build do not establish native browser keyboard focus,
NVDA speech, R22/WCAG acceptance, production recovery, or a full hosted CI pass.
The mutation harness/full `web/check.sh`, Go embedding/build and real Actions
are not executed as part of this bounded ordinary UI task. No workflow,
runner, main branch, real user data, live node or Telegram operation changed.
