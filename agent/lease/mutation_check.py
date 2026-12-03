"""Weaken AuthorizationLease clock guards only in disposable repository copies.

Cases that name the time-namespace test survive when that fixture is skipped;
CI sets MIMAS_LEASE_TIME_NAMESPACE_REQUIRED=1 so they cannot.
"""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
NAMESPACE = 'TestKernelBootClockInTimeNamespace'
CASES = [
 ('accept only on a synchronized clock',
  'lease.go',
  [('case !now.WallSynced || now.BootID == "" || now.Boot < 0:', 'case now.BootID == "" || now.Boot < 0:')],
  'TestAcceptRecordsBothClocksAndRefusesUntrustedInput'),
 ('accept only with a known boot',
  'lease.go',
  [('case !now.WallSynced || now.BootID == "" || now.Boot < 0:', 'case !now.WallSynced || now.Boot < 0:')],
  'TestAcceptRecordsBothClocksAndRefusesUntrustedInput'),
 ('refuse an expired grant',
  'lease.go',
  [('case !wall.Before(expires):', 'case false:')],
  'TestAcceptRecordsBothClocksAndRefusesUntrustedInput'),
 ('refuse clock skew',
  'lease.go',
  [('case expires.After(wall.Add(g.TTL + MaxClockSkew)):', 'case false:')],
  'TestAcceptRecordsBothClocksAndRefusesUntrustedInput'),
 ('configured TTL limit',
  'lease.go',
  [(' || g.TTL > maxTTL:', ':')],
  'TestAcceptRecordsBothClocksAndRefusesUntrustedInput'),
 ('panel deadline bounds the boot clock',
  'lease.go',
  [('now.Boot + min(g.TTL, expires.Sub(wall))', 'now.Boot + g.TTL')],
  'TestPanelDeadlineBoundsTheBootClock'),
 ('stored lease is validated',
  'lease.go',
  [('if !l.valid() {', 'if false {')],
  'TestInvalidStoredLeaseIsExpired'),
 ('stored boot deadline within TTL',
  'lease.go',
  [(' && l.NotAfterBoot-l.BoundBoot <= l.TTL', '')],
  'TestInvalidStoredLeaseIsExpired'),
 ('unknown boot is expired',
  'lease.go',
  [('if now.BootID == "" {\n\t\treturn expired("boot unknown")', 'if false {\n\t\treturn expired("boot unknown")')],
  'TestRebootWithoutSynchronizedClockExpires'),
 ('wall clock behind the receipt is unusable',
  'lease.go',
  [('now.WallSynced && !wall.Before(l.ReceivedWall)', 'now.WallSynced')],
  'TestRebootWithoutSynchronizedClockExpires'),
 ('unsynchronized wall clock is unusable',
  'lease.go',
  [('now.WallSynced && !wall.Before(l.ReceivedWall)', '!wall.Before(l.ReceivedWall)')],
  'TestRebootWithoutSynchronizedClockExpires'),
 ('boot clock backwards expires',
  'lease.go',
  [('if now.Boot < l.BoundBoot {', 'if false {')],
  'TestBootClockBackwardsExpires'),
 ('boot clock backwards expires (kernel)',
  'lease.go',
  [('if now.Boot < l.BoundBoot {', 'if false {')],
  NAMESPACE),
 ('boot clock governs within a boot',
  'lease.go',
  [('remaining = l.NotAfterBoot - now.Boot', 'remaining = wallDeadline.Sub(wall)')],
  'TestWallClockSetBackNeverExtendsWithinOneBoot'),
 ('boot clock governs within a boot (kernel)',
  'lease.go',
  [('remaining = l.NotAfterBoot - now.Boot', 'remaining = wallDeadline.Sub(wall)')],
  NAMESPACE),
 ('synchronized wall clock shortens',
  'lease.go',
  [('remaining = min(remaining, wallDeadline.Sub(wall))', '_ = wallDeadline')],
  'TestSynchronizedWallClockForwardOnlyShortens'),
 ('receipt plus TTL bounds the wall clock',
  'lease.go',
  [('if own := l.ReceivedWall.Add(l.TTL); own.Before(wallDeadline) {', 'if own := l.ReceivedWall.Add(l.TTL); false {')],
  'TestReceiptPlusTTLBoundsTheWallClock'),
 ('after a reboot only a usable wall clock',
  'lease.go',
  [('\tcase wallUsable:\n\t\tremaining = wallDeadline.Sub(wall)', '\tcase true:\n\t\tremaining = wallDeadline.Sub(wall)')],
  'TestRebootWithoutSynchronizedClockExpires'),
 ('expiry at zero',
  'lease.go',
  [('case remaining <= 0:', 'case remaining < 0:')],
  'TestBootClockGovernsWithinOneBoot'),
 ('warning from half',
  'lease.go',
  [('case remaining <= l.TTL/2:', 'case remaining < l.TTL/2:')],
  'TestBootClockGovernsWithinOneBoot'),
 ('rebind to what remains',
  'lease.go',
  [('now.Boot, now.Boot+s.Remaining', 'now.Boot, now.Boot+l.TTL')],
  'TestRebootWithSynchronizedClockRebindsAndThenIgnoresSetback'),
 ('unsynchronized clock rebinds nothing',
  'lease.go',
  [('(!now.WallSynced || now.Wall.Round(0).Before(l.ReceivedWall))', '(now.Wall.Round(0).Before(l.ReceivedWall))')],
  'TestRebootWithoutSynchronizedClockExpires'),
 ('clock behind the receipt rebinds nothing',
  'lease.go',
  [('(!now.WallSynced || now.Wall.Round(0).Before(l.ReceivedWall))', '(!now.WallSynced)')],
  'TestRebootWithoutSynchronizedClockExpires'),
 ('expiry on a usable clock is pinned',
  'lease.go',
  [('if s.State == Expired && (!now.WallSynced || now.Wall.Round(0).Before(l.ReceivedWall)) {', 'if s.State == Expired {')],
  'TestExpiryOnAUsableClockAfterRebootIsPinned'),
 ('expiry is pinned in the store',
  'lease.go',
  [('if s.State == Expired && (!now.WallSynced || now.Wall.Round(0).Before(l.ReceivedWall)) {', 'if s.State == Expired {')],
  'TestRebootRebindsDurablyBeforeAnyDeadline'),
 ('invalid record is not rebound',
  'lease.go',
  [('now.BootID == l.BootID || !l.valid() {', 'now.BootID == l.BootID {')],
  'TestInvalidStoredLeaseIsExpired'),
 ('user name format',
  'lease.go',
  [('!validUser(g.User)', 'g.User == ""')],
  'TestInstallOnlyWhatTheClockAndVersionAllow'),
 ('store: commit persists',
  'store.go',
  [('return s.commit(tx)', '_ = tx; return nil')],
  'TestStoreKeepsLeasesAcrossReopen'),
 ('store: failed commit is an error',
  'store.go',
  [('return s.commit(tx)', '_ = s.commit(tx); return nil')],
  'TestFailedWriteGivesNoLeaseAndNoDeadline'),
 ('store: full disk is an error',
  'store.go',
  [('return s.commit(tx)', '_ = s.commit(tx); return nil')],
  'TestLeaseStoreOnFullFilesystem'),
 ('store: no lease after a failed write',
  'store.go',
  [('if err != nil {\n\t\treturn Lease{}, err\n\t}\n\treturn l, nil', 'if err != nil {\n\t\treturn l, err\n\t}\n\treturn l, nil')],
  'TestFailedWriteGivesNoLeaseAndNoDeadline'),
 ('store: no deadlines after a failed write',
  'store.go',
  [('if err != nil {\n\t\treturn EngineLeases{}, err\n\t}', 'if err != nil {\n\t\treturn EngineLeases{Engine: engine, BootID: now.BootID, NotAfterBoot: users}, err\n\t}')],
  'TestFailedWriteGivesNoLeaseAndNoDeadline'),
 ('store: no deadlines on a full disk',
  'store.go',
  [('if err != nil {\n\t\treturn EngineLeases{}, err\n\t}', 'if err != nil {\n\t\treturn EngineLeases{Engine: engine, BootID: now.BootID, NotAfterBoot: users}, err\n\t}')],
  'TestLeaseStoreOnFullFilesystem'),
 ('store: rebinding is stored',
  'store.go',
  [('v.Leases[user], l, changed = r, r, true', 'l, changed = r, true')],
  'TestRebootRebindsDurablyBeforeAnyDeadline'),
 ('store: rebinding is a change',
  'store.go',
  [('v.Leases[user], l, changed = r, r, true', 'v.Leases[user], l = r, r')],
  'TestRebootRebindsDurablyBeforeAnyDeadline'),
 ('store: rebinding survives process death',
  'store.go',
  [('v.Leases[user], l, changed = r, r, true', 'v.Leases[user], l = r, r')],
  'TestProcessDeathKeepsLeasesConsistent'),
 ('store: bound engine only',
  'store.go',
  [('if v.Engine == "" || v.Engine != engine {', 'if v.Engine == "" {')],
  'TestStoreIsBoundToNodeEpochAndEngine'),
 ('store: some engine must be bound',
  'store.go',
  [('if v.Engine == "" || v.Engine != engine {', 'if v.Engine != engine {')],
  'TestNoDeadlinesForAnUnboundEngineName'),
 ('store: no deadlines without a boot',
  'store.go',
  [('if now.BootID == "" {\n\t\treturn EngineLeases{}, ErrClockUntrusted', 'if false {\n\t\treturn EngineLeases{}, ErrClockUntrusted')],
  'TestRebootWithoutSynchronizedClockGivesNoDeadline'),
 ('store: identity on open',
  'store.go',
  [('if err == nil && v.Identity != id {', 'if err == nil && v.Identity != id && false {')],
  'TestStoreIsBoundToNodeEpochAndEngine'),
 ('store: identity on every change',
  'store.go',
  [('if v.Identity != s.identity {', 'if v.Identity != s.identity && false {')],
  'TestChangeRefusesAnotherIdentityUnderTheHandle'),
 ('store: stored state validated',
  'store.go',
  [('\tif err := v.validate(); err != nil {\n\t\treturn state{}, err', '\tif err := v.validate(); err != nil && false {\n\t\treturn state{}, err')],
  'TestUnsafeOrForeignStateNeverOpens'),
 ('store: lease key is its user',
  'store.go',
  [('if user != l.User || ', 'if ')],
  'TestUnsafeOrForeignStateNeverOpens'),
 ('store: older version refused',
  'store.go',
  [('if ok && l.Version < old.Version {', 'if false && l.Version < old.Version {')],
  'TestInstallOnlyWhatTheClockAndVersionAllow'),
 ('store: bounded',
  'store.go',
  [('if !ok && len(v.Leases) >= s.limit {', 'if false {')],
  'TestStoreIsBounded'),
 ('store: renewal needs no room',
  'store.go',
  [('if !ok && len(v.Leases) >= s.limit {', 'if len(v.Leases) >= s.limit {')],
  'TestStoreIsBounded'),
 ('db: private files only',
  'db.go',
  [('runtime.GOOS != "windows" && info.Mode().Perm()&0o077 != 0', 'false')],
  'TestUnsafeOrForeignStateNeverOpens'),
 ('db: reject symlinks',
  'db.go',
  [('info, err := os.Lstat(path)', 'info, err := os.Stat(path)')],
  'TestUnsafeOrForeignStateNeverOpens'),
 ('db: known format only',
  'db.go',
  [('app != applicationID || version != schemaVersion || ', '')],
  'TestUnsafeOrForeignStateNeverOpens'),
 ('db: refused file inspected read-only',
  'db.go',
  [('db, err := connect(path, "ro")', 'db, err := connect(path, "rw")')],
  'TestRefusedStoreWithPendingWALIsLeftUnchanged'),
 ('db: write lock is immediate',
  'db.go',
  [('q.Set("_txlock", "immediate")', 'q.Set("_txlock", "deferred")')],
  'TestDurableSettingsOnEveryConnection'),
 ('db: FULL on every connection',
  'db.go',
  [('"synchronous(FULL)"', '"synchronous(NORMAL)"'), ('"synchronous": 2', '"synchronous": 1')],
  'TestDurableSettingsOnEveryConnection'),
 ('db: WAL on every connection',
  'db.go',
  [('"journal_mode(WAL)"', '"journal_mode(DELETE)"'), ('mode != "wal"', 'mode != "delete"')],
  'TestDurableSettingsOnEveryConnection'),
 ('store: required disk-full fixture never skips',
  'disk_full_linux_test.go',
  [('if os.Getenv("MIMAS_JOURNAL_DISK_FULL_REQUIRED") == "1" {', 'if false {')],
  'TestLeaseDiskFullFixtureCannotSilentlySkipWhenRequired'),
 ('engine deadline only on this boot',
  'lease.go',
  [('if now.BootID == "" || now.BootID != l.BootID {', 'if now.BootID == "" {')],
  'TestRebootWithSynchronizedClockRebindsAndThenIgnoresSetback'),
 ('no engine deadline when expired',
  'lease.go',
  [('if s.State == Expired {\n\t\treturn 0, false', 'if false {\n\t\treturn 0, false')],
  'TestEngineDeadlineOnlyForAUsableLeaseOfThisBoot'),
 ('wall time without monotonic reading',
  'clock.go',
  [('wall := now().Round(0)', 'wall := now()')],
  'TestReaderReadsBothClocksWithoutMonotonicTime'),
 ('unknown synchronization is an error',
  'clock.go',
  [('\tif err != nil {\n\t\treturn Clock{}, fmt.Errorf("lease: wall-clock synchronization unknown: %w", err)',
    '\tif false {\n\t\treturn Clock{}, fmt.Errorf("lease: wall-clock synchronization unknown: %w", err)')],
  'TestReaderRefusesWhatItCannotTrust'),
 ('one boot per reading',
  'clock.go',
  [('if after != before {', 'if after != before && false {')],
  'TestReaderRefusesWhatItCannotTrust'),
 ('uptime with two decimals',
  'clock.go',
  [('len(fraction) != 2', 'len(fraction) > 2')],
  'TestParseUptime'),
 ('boot id ends with a newline',
  'clock.go',
  [('if !ok || len(id) != 36 {', 'if !ok && false || len(id) != 36 {')],
  'TestParseBootID'),
 ('boot id is lowercase hex',
  'clock.go',
  [("(c < 'a' || c > 'f')", "(c < 'A' || c > 'f')")],
  'TestParseBootID'),
 ('required time namespace never skips silently',
  'clock_linux_test.go',
  [('if os.Getenv("MIMAS_LEASE_TIME_NAMESPACE_REQUIRED") == "1" {', 'if false {')],
  'TestTimeNamespaceFixtureCannotSilentlySkipWhenRequired'),
]


def main():
    chosen = [c for c in CASES if os.environ.get("MIMAS_AGENT_MUTATION_FILTER", "") in c[0]]
    if not chosen:
        raise SystemExit("no mutation cases selected")
    source = ROOT / "agent" / "lease"
    tests = "\n".join(p.read_text(encoding="utf-8") for p in source.glob("*_test.go"))
    for name, file, replacements, test in chosen:
        if not re.search(r"func " + re.escape(test) + r"\(", tests):
            raise SystemExit("missing regression test: " + name)
        text = (source / file).read_text(encoding="utf-8")
        for before, after in replacements:
            if text.count(before) != 1:
                raise SystemExit("nonunique anchor: " + name + ": " + repr(before))
    failed = []
    with tempfile.TemporaryDirectory(prefix="mimas-agent-mutation-cache-") as cache:
        env = dict(os.environ, GOCACHE=cache, GOFLAGS=(os.environ.get("GOFLAGS", "") + " -trimpath -buildvcs=false").strip())
        for name, file, replacements, test in chosen:
            with tempfile.TemporaryDirectory(prefix="mimas-agent-mutation-") as directory:
                target = Path(directory)
                for f in ("go.mod", "go.sum"):
                    shutil.copyfile(ROOT / f, target / f)
                shutil.copytree(ROOT / "agent", target / "agent", ignore=shutil.ignore_patterns("__pycache__", "*.py"))
                args = [os.environ.get("GO_BIN", "go"), "test", "-count=1", "-run", "^"+test+"$", "./agent/lease"]
                baseline = subprocess.run(args, cwd=target, env=env, capture_output=True, text=True, timeout=300)
                if baseline.returncode:
                    raise SystemExit("baseline failed: " + name + "\n" + baseline.stdout + baseline.stderr)
                path = target / "agent" / "lease" / file
                text = path.read_text(encoding="utf-8")
                for before, after in replacements:
                    text = text.replace(before, after)
                path.write_text(text, encoding="utf-8", newline="\n")
                mutant = subprocess.run(args, cwd=target, env=env, capture_output=True, text=True, timeout=300)
                output = mutant.stdout + mutant.stderr
                caught = mutant.returncode != 0 and "--- FAIL" in output and "[build failed]" not in output and "setup failed" not in output
                if caught:
                    print("CAUGHT " + name, flush=True)
                else:
                    failed.append(name)
                    print("SURVIVED or invalid " + name + "\n" + output, flush=True)
    print(f"{len(chosen)-len(failed)}/{len(chosen)} lease mutations caught", flush=True)
    if failed:
        raise SystemExit("survived or invalid: " + ", ".join(failed))


if __name__ == "__main__":
    main()
