"""Weaken revocation guards only in disposable copies of patched Xray."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

CASES = [
    ("live user counters cannot wait until splice EOF", "proxy/proxy.go", "ok && counted.Counter != nil", "false && ok && counted.Counter != nil", "./proxy", "TestMimasLiveCounterVisibleBeforeCopyEnds"),
    ("task worker remains owned through final accounting", "common/task/mimas_barrier.go", "return barrier.Join(nil)", "return func() {}, true", "./common/task", "TestMimasTaskCancellationWaitsForFinalAccounting"),
    ("task release follows worker completion", "common/task/task.go", "defer release()", "release()", "./common/task", "TestMimasTaskErrorRetainsSiblingAccounting"),
    ("revoked task cannot start", "common/task/task.go", "if !ok {\n\t\t\treturn context.Canceled\n\t\t}", "if !ok {\n\t\t\trelease = func() {}\n\t\t}", "./common/task", "TestMimasRevokedTaskCannotStartWork"),
    ("detached context retains accounting owner", "common/session/mimas_revocation.go", "return ContextWithRevocationScope(detached, scope), func() { stop(); cancel() }", "return detached, func() { stop(); cancel() }", "./common/session", "TestMimasDetachedContextRetainsAccountingOwner"),
    ("scope rejects late join", "common/session/mimas_revocation.go", "if s.revoked {", "if false && s.revoked {", "./common/session", "TestMimasRevokeCancelsScopeAndFencesNewJoin"),
    ("scope cancels detached owner", "common/session/mimas_revocation.go", "s.cancel()", "// omitted owner cancel", "./common/session", "TestMimasRevokeCancelsScopeAndFencesNewJoin"),
    ("confirmation waits for resource release", "common/session/mimas_revocation.go", "len(s.active) == 0", "true", "./common/session", "TestMimasRevokeWaitsForResourceRelease"),
    ("confirmation waits for stop completion", "common/session/mimas_revocation.go", "s.stopping == 0", "true", "./common/session", "TestMimasBlockedStopCannotIgnoreRevokeDeadline"),
    ("stop callbacks actually invoked", "common/session/mimas_revocation.go", "\n\t\t\t\tf()\n", "\n // omitted stop\n", "./common/session", "TestMimasRevokeWaitsForResourceRelease"),
    ("concurrent confirmation waits for cancel", "common/session/mimas_revocation.go", "len(stops) + 1", "len(stops)", "./common/session", "TestMimasConcurrentRevokeCannotConfirmBeforeContextCancellation"),
    ("new user is a new generation", "proxy/vless/inbound/mimas_users.go", "fresh := *u\n\treturn r.validator.Add(&fresh)", "return r.validator.Add(u)", "./proxy/vless/inbound", "TestMimasUsersStaleAuthenticationCannotEnterReaddedGeneration"),
    ("draining user cannot be readded", "proxy/vless/inbound/mimas_users.go", "if r.retired[strings.ToLower(u.Email)] != nil {", "if false && r.retired[strings.ToLower(u.Email)] != nil {", "./proxy/vless/inbound", "TestMimasUsersTimedOutRemoveRetainsBarrierForRetry"),
    ("timed-out remove retains retry scope", "proxy/vless/inbound/mimas_users.go", "r.retired[key] = scope", "_ = scope", "./proxy/vless/inbound", "TestMimasUsersTimedOutRemoveRetainsBarrierForRetry"),
    ("failed cleanup does not forget old resources", "proxy/vless/inbound/mimas_users.go", "if err == nil {", "if true {", "./proxy/vless/inbound", "TestMimasUsersTimedOutRemoveRetainsBarrierForRetry"),
    ("authentication belongs to current identity", "proxy/vless/inbound/mimas_users.go", "r.validator.Get(account.ID.UUID()) != u", "false", "./proxy/vless/inbound", "TestMimasUsersStaleAuthenticationCannotEnterReaddedGeneration"),
    ("closed inbound rejects user", "proxy/vless/inbound/mimas_users.go", "if r.closed {", "if false && r.closed {", "./proxy/vless/inbound", "TestMimasUsersCloseRejectsFutureUserAndSession"),
    ("closed inbound rejects session", "proxy/vless/inbound/mimas_users.go", "if r.closed || u == nil {", "if u == nil {", "./proxy/vless/inbound", "TestMimasUsersCloseRejectsFutureUserAndSession"),
    ("XUDP global ID belongs to user generation", "common/mux/mimas_owner.go", "Owner: session.RevocationScopeFromContext(ctx)", "Owner: nil", "./common/mux", "TestMimasXUDPGlobalIDCannotCrossUserOrReaddGeneration"),
    ("detached context follows owner revocation", "common/session/mimas_revocation.go", "stop := context.AfterFunc(scope.Context(), cancel)", "stop := func() bool { return true }", "./common/session", "TestMimasDetachedContextSurvivesTransportButNotUserRevoke"),
    ("outbound cache pointer is read under manager lock", "app/proxyman/outbound/outbound.go",
     'func (m *Manager) Select(selectors []string) []string {\n\tm.access.RLock()\n\tdefer m.access.RUnlock()\n\tkey := strings.Join(selectors, ",")\n\tif cache, ok := m.tagsCache.Load(key); ok {\n\t\treturn cache.([]string)\n\t}\n\n\ttags :=',
     'func (m *Manager) Select(selectors []string) []string {\n\tkey := strings.Join(selectors, ",")\n\tif cache, ok := m.tagsCache.Load(key); ok {\n\t\treturn cache.([]string)\n\t}\n\tm.access.RLock()\n\tdefer m.access.RUnlock()\n\ttags :=',
     "./app/proxyman/outbound", "TestTagsCache"),
    ("revocation retains original link resources", "app/proxyman/outbound/handler.go",
     "scope.Join(func() {\n\t\t\tcancelOwned()\n\t\t\tcommon.Interrupt(ownedReader)\n\t\t\tcommon.Interrupt(ownedWriter)\n\t\t})",
     "scope.Join(func() {\n\t\t\tcancelOwned()\n\t\t\tcommon.Interrupt(link.Reader)\n\t\t\tcommon.Interrupt(link.Writer)\n\t\t})",
     "./app/proxyman/outbound", "TestMimasDispatchRetainsOriginalResourcesAcrossLinkDecoration"),
]


def run(go, directory, package, test):
    return subprocess.run([go, "test", "-p=2", "-trimpath", "-race", "-count=1", "-timeout=20s", package, "-run", "^" + test + "$"],
                          cwd=directory, capture_output=True, text=True, timeout=240)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--go", default=os.environ.get("GO_BIN", "go"))
    parser.add_argument("--case", help="run one named case for an incremental local check")
    args = parser.parse_args()
    source = args.source.resolve()
    cases = [case for case in CASES if args.case is None or case[0] == args.case]
    if not cases:
        parser.error("unknown mutation case")
    for name, filename, anchor, _, _, _ in cases:
        if (source / filename).read_text().count(anchor) != 1:
            raise SystemExit("nonunique mutation anchor: " + name)
    print(f"Verified mutation anchors: {len(cases)}", flush=True)
    for name, filename, anchor, replacement, package, test in cases:
        with tempfile.TemporaryDirectory(prefix="mimas-xray-mutation-") as directory:
            target = Path(directory) / "source"
            shutil.copytree(source, target, ignore=shutil.ignore_patterns(".git", "__pycache__"))
            baseline = run(args.go, target, package, test)
            if baseline.returncode:
                raise SystemExit("baseline failed: " + name + "\n" + baseline.stdout + baseline.stderr)
            path = target / filename
            path.write_text(path.read_text().replace(anchor, replacement))
            mutated = run(args.go, target, package, test)
            output = mutated.stdout + mutated.stderr
            if "[build failed]" in output or "panic: test timed out" in output:
                raise SystemExit("invalid mutation: " + name + "\n" + output)
            if mutated.returncode == 0 or "--- FAIL:" not in output:
                raise SystemExit("SURVIVED " + name + "\n" + output)
            print("CAUGHT " + name, flush=True)


if __name__ == "__main__":
    main()
