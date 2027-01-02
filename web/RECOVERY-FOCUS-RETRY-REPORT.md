# A2 recovery: focus after a failed preflight

Date: 2026-12-20. Base: `d0ed5a4d415c40b3885d7b0150f09dd1d56db1b2`
(draft PR #131). This is an automated DOM-level fix, not native-browser acceptance.

## Evidence and change

The preceding Actions UI run failed because confirmation focus became `body`
after a failed preflight. A deferred fake-panel response makes the busy render
observable without sleeps. jsdom did not reliably reproduce the disabled-control
blur by itself, so the regression explicitly blurs the focused confirmation
**after** asserting that its native `disabled` state has committed. Against the
base implementation this fails with `body` instead of the confirmation button.
This models the reported focus-loss path; it does not prove its browser cause.

The control remains natively disabled while waiting or showing TOTP. On an error,
focus returns only if this submission owned it and focus is still on `body`.
An intervening focus move is remembered, even if the other target later blurs.
A success or conflict-triggered parent refresh never restores the old focus.
Opening/cancelling review moves focus before paint, only when review changes.
A synchronous ref additionally blocks a duplicate submit before React commits
the disabled state. Readiness, restore-ID checks, TOTP and server authorization
are unchanged.

## Verification

Node `26.13.1`, matching `web/.node-version`; the downloaded archive matched the
official Node SHA-256 manifest. Dependencies installed from the lockfile with
`npm ci --ignore-scripts --no-audit --no-fund`.

On the final source:

- `cd web && npm test -- --maxWorkers=1`: **9 files, 105 tests passed** (47.75 s).
  The suite previously had 98 tests; seven cases were added and the existing
  preflight-focus test now holds its response and models disabled-control blur.
- `npm run -s typecheck`: passed.
- `npm run -s build`: passed, Vite production bundle generated locally.
- `git diff --check`: passed.
- All **136 mutation anchors** occur exactly once (static validation only).

Six targeted mutations were applied to disposable copies and rejected by
**AssertionError**, not by timeout, missing anchors or compilation failure:

1. Remove focus on opening review.
2. Remove focus on cancelling review.
3. Remove failed-request focus restoration.
4. Forget intervening deliberate focus navigation.
5. Restore focus on success/conflict as though it were an error.
6. Remove the synchronous duplicate-submit guard.

The new four cases are registered in `web/tools/mutation_check.py`. Targeted
checks used `npx vitest run src/recovery.test.tsx -t <case pattern>`; patterns were
`moves keyboard focus`, `does not steal focus back`,
`does not reclaim deliberately moved`, `does not restore the old focus`, and
`blocks a second submit`. The refresh test isolates `FinishRecovery` with a
parent-refresh stub so App unmounting cannot hide an over-eager focus effect.
Other new tests exercise the App entry point, failed preflight, TOTP retry,
remaining native disabled controls, no POST on failure and no duplicate request.

An exploratory focused run hit the existing five-second timeout in two older
axe/multi-scenario cases. Both subsequent complete single-worker runs passed
(first 104 tests, then the final 105); no timeout or repository concurrency
configuration was changed. The first App-only refresh assertion did not catch
its proposed mutation; it was replaced with the isolated boundary test above,
which caught it for both success and conflict.

## Limits

No manual browser, native keyboard acceptance, clean-VPS acceptance, live panel,
Telegram, production data or secrets were used. The complete historical UI
mutation matrix and `web/check.sh` were **not** run. No Go embedded-binary test
was added or claimed. Overall GitHub CI and A2/release acceptance remain separate
checks; the prior panel mutation jobs did not complete.
