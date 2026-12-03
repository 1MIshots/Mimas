"""Weaken accounting-journal guards only in disposable repository copies."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
CASES = [('commit persists state',
  'db.go',
  [('return s.commit(tx)', 'return nil')],
  'TestReadingAndLastSeenSurviveReopen'),
 ('ambiguous commit stays an error',
  'db.go',
  [('return s.commit(tx)', '_ = s.commit(tx); return nil')],
  'TestWriteAndAmbiguousCommitErrorsNeverLoseOrDoubleBytes'),
 ('write lock is immediate',
  'db.go',
  [('q.Set("_txlock", "immediate")', 'q.Set("_txlock", "deferred")')],
  'TestDurabilityOnEveryConnectionAndImmediateWriteLock'),
 ('pool stays bounded',
  'db.go',
  [('db.SetMaxOpenConns(1)', 'db.SetMaxOpenConns(2)')],
  'TestDurabilityOnEveryConnectionAndImmediateWriteLock'),
 ('FULL on replacement connections',
  'db.go',
  [('"synchronous(FULL)"', '"synchronous(NORMAL)"'), ('"synchronous": 2', '"synchronous": 1')],
  'TestDurabilityOnEveryConnectionAndImmediateWriteLock'),
 ('WAL on replacement connections',
  'db.go',
  [('"journal_mode(WAL)"', '"journal_mode(DELETE)"'), ('mode != "wal"', 'mode != "delete"')],
  'TestDurabilityOnEveryConnectionAndImmediateWriteLock'),
 ('identity on open',
  'db.go',
  [('if stats.Identity != id {', 'if stats.Identity != id && false {')],
  'TestUnsafeOrForeignStateNeverBecomesEmpty'),
 ('known schema only',
  'db.go',
  [('version != schemaVersion || ', '')],
  'TestUnsafeOrForeignStateNeverBecomesEmpty'),
 ('private files only',
  'db.go',
  [('runtime.GOOS != "windows" && info.Mode().Perm()&0o077 != 0', 'false')],
  'TestUnsafeOrForeignStateNeverBecomesEmpty'),
 ('reject symlink directory',
  'db.go',
  [('info, err := os.Lstat(path)', 'info, err := os.Stat(path)')],
  'TestUnsafeOrForeignStateNeverBecomesEmpty'),
 ('validate stored state',
  'store.go',
  [('if err := v.validate(); err != nil {', 'if err := v.validate(); err != nil && false {')],
  'TestInvalidStoredSnapshotIsRefused'),
 ('whole reading rolls back on error',
  'store.go',
  [('if err = f(&v); err != nil {', 'if err = f(&v); false {')],
  'TestWholeReadingRollsBackWhenQueueIsFull'),
 ('missing counters are not zero',
  'store.go',
  [('if _, ok := counters[id]; !ok {', 'if _, ok := counters[id]; !ok && false {')],
  'TestBadCountersNeverBecomeZeroOrAnotherRun'),
 ('regression gives explicit counter error',
  'store.go',
  [('if cur.Up < prev.Up || cur.Down < prev.Down {',
    'if (cur.Up < prev.Up || cur.Down < prev.Down) && false {')],
  'TestBadCountersNeverBecomeZeroOrAnotherRun'),
 ('deltas use last reading',
  'store.go',
  [('v.issue(id, "usage", Counters{cur.Up - prev.Up, cur.Down - prev.Down}, cur)',
    'v.issue(id, "usage", cur, cur)')],
  'TestReadingAndLastSeenSurviveReopen'),
 ('last reading is committed',
  'store.go',
  [('v.Last[id] = cur', '_ = cur')],
  'TestReadingAndLastSeenSurviveReopen'),
 ('restart retains every unknown tail',
  'store.go',
  [('for _, id := range sorted(v.Last) {', 'for _, id := range []string(nil) {')],
  'TestFinalAndLostPreserveCumulativeChains'),
 ('new counter epoch',
  'store.go',
  [('v.Run.CounterEpoch + 1', 'v.Run.CounterEpoch')],
  'TestFinalAndLostPreserveCumulativeChains'),
 ('queue full is explicit backpressure',
  'store.go',
  [('if len(v.Pending) >= v.Capacity {', 'if len(v.Pending) > v.Capacity {')],
  'TestWholeReadingRollsBackWhenQueueIsFull'),
 ('finalized right no longer served',
  'store.go',
  [('delete(v.Last, id)', 'delete(v.Last, "absent")')],
  'TestFinalAndLostPreserveCumulativeChains'),
 ('ACK bounded by sent prefix',
  'store.go',
  [('acked > d.through', 'acked > math.MaxInt64')],
  'TestAckBoundToActualDeliveryAndHandle'),
 ('ACK belongs to this handle',
  'store.go',
  [('d.store != s', 'false')],
  'TestAckBoundToActualDeliveryAndHandle'),
 ('delivery byte sum never overflows',
  'store.go',
  [('if b.Up+b.Down > math.MaxInt64-total {', 'if false {')],
  'TestIntegerLimitsAndDeliverySumNeverWrap'),
 ('failed launch returns no identity',
  'store.go',
  [('return Run{}, err\n\t}\n\treturn out, nil', 'return out, nil\n\t}\n\treturn out, nil')],
  'TestFailedRunCreationNeverReturnsLaunchIdentity'),
 ('SQLite write error is returned',
  'store.go',
  [('_, err = tx.ExecContext(ctx, `UPDATE accounting SET data=? WHERE singleton=1`, data)\n'
    '\t\treturn err',
    '_, err = tx.ExecContext(ctx, `UPDATE accounting SET data=? WHERE singleton=1`, data)\n'
    '\t\treturn nil')],
  'TestSqliteWriteErrorKeepsReadingAndOutboxAtomic')]


def main():
    chosen = [c for c in CASES if os.environ.get("MIMAS_AGENT_MUTATION_FILTER", "") in c[0]]
    if not chosen:
        raise SystemExit("no mutation cases selected")
    source = ROOT / "agent" / "accounting"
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
                args = [os.environ.get("GO_BIN", "go"), "test", "-count=1", "-run", "^"+test+"$", "./agent/accounting"]
                baseline = subprocess.run(args, cwd=target, env=env, capture_output=True, text=True, timeout=300)
                if baseline.returncode:
                    raise SystemExit("baseline failed: " + name + "\n" + baseline.stdout + baseline.stderr)
                path = target / "agent" / "accounting" / file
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
    print(f"{len(chosen)-len(failed)}/{len(chosen)} accounting mutations caught", flush=True)
    if failed:
        raise SystemExit("survived or invalid: " + ", ".join(failed))


if __name__ == "__main__":
    main()
