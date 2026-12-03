"""Weaken accounting-journal guards only in disposable repository copies."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
CASES = [('disk full: failed commit is an error',
  'db.go',
  [('return s.commit(tx)', '_ = s.commit(tx); return nil')],
  'TestAccountingOnFullFilesystem'),
 ('disk full: failed launch returns no identity',
  'store.go',
  [('return Run{}, err\n\t}\n\treturn out, nil', 'return out, nil\n\t}\n\treturn out, nil')],
  'TestAccountingOnFullFilesystem'),
 ('disk full: failed reading reports its error',
  'store.go',
  [('\t\treturn err\n\t}\n\treturn readingErr', '\t\treturn readingErr\n\t}\n\treturn readingErr')],
  'TestAccountingOnFullFilesystem'),
 ('disk full: failed begin returns no ticket',
  'collection.go',
  [('return nil, err\n\t}\n\treturn ticket, nil', 'return ticket, nil\n\t}\n\treturn ticket, nil')],
  'TestAccountingOnFullFilesystem'),
 ('disk full: failed completion reports its error',
  'collection.go',
  [('\t\treturn err\n\t}\n\treturn readingErr', '\t\treturn readingErr\n\t}\n\treturn readingErr')],
  'TestAccountingOnFullFilesystem'),
 ('disk full: required fixture never skips silently',
  'disk_full_linux_test.go',
  [('if os.Getenv("MIMAS_JOURNAL_DISK_FULL_REQUIRED") == "1" {\n\t\tt.Fatal(message)',
    'if false {\n\t\tt.Fatal(message)')],
  'TestAccountingDiskFullFixtureCannotSilentlySkipWhenRequired'),
 ('commit persists state',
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
  [('if v.Identity != id {', 'if v.Identity != id && false {')],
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
  'TestRestartWaitsForLostRecordsToFit'),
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
  'TestSqliteWriteErrorKeepsReadingAndOutboxAtomic'),
 ('collection: failed begin never returns a ticket',
  'collection.go',
  [('return nil, err\n\t}\n\treturn ticket, nil', 'return ticket, err\n\t}\n\treturn ticket, nil')],
  'TestBeginAndCompletionWriteErrorsNeverGrantFreshness'),
 ('collection: reading generations never repeat',
  'collection.go',
  [('v.Readings++', 'v.Readings = 1')],
  'TestConcurrentCollectionsAllocateUniqueDurableGenerations'),
 ('collection: stale generation cannot complete',
  'collection.go',
  [('v.Run != reading.run || v.Readings != reading.id', 'v.Run != reading.run')],
  'TestCollectionCannotCompleteFromStaleOrForeignTickets'),
 ('collection: ticket belongs to this handle',
  'collection.go',
  [('reading.store != s', 'false')],
  'TestCollectionCannotCompleteFromStaleOrForeignTickets'),
 ('collection: completed snapshot cannot change',
  'collection.go',
  [('v.CompletedHash == digest', 'true')],
  'TestAmbiguousCollectionCommitIsIdempotentForTheSameTicket'),
 ('collection: full reading publishes a mark',
  'collection.go',
  [('candidate.Collection = &Collection{ID: reading.id, Through: candidate.NextSeq}',
    'candidate.Collection = nil')],
  'TestCollectionPersistsWithEveryBatchButOnlyForItsProcess'),
 ('collection: mark covers the entire reading',
  'collection.go',
  [('Through: candidate.NextSeq', 'Through: candidate.AckedSeq')],
  'TestCollectionPersistsWithEveryBatchButOnlyForItsProcess'),
 ('collection: counter state does not alias a failed candidate',
  'collection.go',
  [('v.Last = maps.Clone(v.Last)', '_ = v.Last')],
  'TestCollectionFailureDoesNotCommitPartialCounterChanges'),
 ('collection: failed counter snapshot returns its error',
  'collection.go',
  [('return readingErr', 'return nil')],
  'TestFailedOrUnfinishedCollectionCannotSupplyFreshness'),
 ('collection: generation exhaustion never wraps',
  'collection.go',
  [('if v.Readings == math.MaxInt64 {', 'if v.Readings == math.MaxInt64 && false {')],
  'TestCollectionIDIsMonotonicAcrossRunsAndCannotWrap'),
 ('collection: old ACK never retires a newer zero reading',
  'store.go',
  [('d.collectionID == v.Collection.ID', 'true')],
  'TestBeginClearsOldCollectionBeforeReadingAndOldAckCannotRetireNewOne'),
 ('collection: partial ACK cannot retire a complete reading',
  'store.go',
  [('acked >= v.Collection.Through', 'acked >= 0')],
  'TestPartialAckAndOldByteOnlyDeliveryCannotRetireCollection'),
 ('collection: zero-byte reading can be acknowledged',
  'store.go',
  [('if acked > v.AckedSeq {', 'if acked <= v.AckedSeq { return nil }; if acked > v.AckedSeq {')],
  'TestBeginClearsOldCollectionBeforeReadingAndOldAckCannotRetireNewOne'),
 ('collection: new engine never resets reading IDs',
  'store.go',
  [('v.Run = Run{hex.EncodeToString(random[:]), v.Run.CounterEpoch + 1}',
    'v.Readings = 0; v.Run = Run{hex.EncodeToString(random[:]), v.Run.CounterEpoch + 1}')],
  'TestCollectionIDIsMonotonicAcrossRunsAndCannotWrap'),
 ('collection: snapshot changes invalidate old freshness',
  'collection.go',
  [('v.Collection = nil', '_ = v.Collection')],
  'TestEveryMutationOfTheEngineSnapshotInvalidatesCollection'),
 ('collection: unfinished read never invents a wire mark',
  'store.go',
  [('d.collectionID = c.ID\n\t}',
    'd.collectionID = c.ID\n'
    '\t} else if v.ActiveReading { d.Collected = &Collection{ID:v.Readings,Through:through} }')],
  'TestFailedOrUnfinishedCollectionCannotSupplyFreshness'),
 ('collection: a mark of an earlier process is not delivered',
  'store.go',
  [('if v.Collection != nil && v.Collection.ID > s.readBefore {', 'if v.Collection != nil {')],
  'TestCollectionMarkIsDeliveredOnlyByTheProcessThatRead'),
 ('collection: the first reading number of this process is fixed at open',
  'db.go',
  [('s.readBefore = v.Readings', 's.readBefore = 0')],
  'TestCollectionMarkIsDeliveredOnlyByTheProcessThatRead'),
 ('refused state inspected read-only',
  'db.go',
  [('connectMode(path, "ro", false)', 'connectMode(path, "rw", false)')],
  'TestRefusedStateWithPendingWALIsLeftUnchanged'),
 ('collection: older on-disk format refused',
  'db.go',
  [('const schemaVersion = 2', 'const schemaVersion = 1')],
  'TestCollectionFormatVersionRefusesAnOlderJournalWithoutReset')]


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
