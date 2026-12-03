"""Weaken command-journal guards only in disposable repository copies."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
CASES = [
    ("disk full: failed intent never grants execution", "commands.go", [("return Receipt{}, err\n\t} // a failed/ambiguous commit", "return Receipt{Entry: receipt.Entry, Permit: &Permit{store: s, ref: c.Ref}}, nil\n\t} // a failed/ambiguous commit")], "TestJournalOnFullFilesystem"),
    ("disk full: failed result never reports success", "commands.go", [("return Entry{}, err\n\t}\n\treturn out, nil", "return out, nil\n\t}\n\treturn out, nil")], "TestJournalOnFullFilesystem"),
    ("disk full: failed purge never reports success", "commands.go", [("return 0, err\n\t}\n\treturn n, nil", "return n, nil\n\t}\n\treturn n, nil")], "TestJournalOnFullFilesystem"),
    ("transaction really commits", "db.go", [("return s.commit(tx)", "return nil")], "TestCommittedIntentSurvivesReopenWithoutAnotherPermit"),
    ("ambiguous commit never grants execution", "db.go", [("return s.commit(tx)", "_ = s.commit(tx); return nil")], "TestWriteFailureAndAmbiguousCommitNeverGrantAPermit"),
    ("new identities validated before filesystem writes", "db.go", [("return nodeIDPattern.MatchString(id.NodeID) && id.Epoch > 0", "return true")], "TestInvalidIdentitiesCannotCreateState"),
    ("node and epoch checked when opening", "db.go", [("if stats.Identity != id {", "if stats.Identity != id && false {")], "TestMissingCorruptOrDifferentStateNeverInitializesItself"),
    ("foreign database refused", "db.go", [("app != applicationID || ", "")], "TestUnknownSchemaAndUnsafePathsAreRefused"),
    ("refused journal inspected read-only", "db.go", [('url.Values{"mode": {"ro"}}', 'url.Values{"mode": {"rw"}}')], "TestRefusedJournalWithPendingWALIsLeftUnchanged"),
    ("future schema refused", "db.go", [("version != schemaVersion || ", "")], "TestUnknownSchemaAndUnsafePathsAreRefused"),
    ("private filesystem modes required", "db.go", [("runtime.GOOS != \"windows\" && info.Mode().Perm()&0o077 != 0", "false")], "TestUnknownSchemaAndUnsafePathsAreRefused"),
    ("symlink directory never followed", "db.go", [("info, err := os.Lstat(path)", "info, err := os.Stat(path)")], "TestUnknownSchemaAndUnsafePathsAreRefused"),
    ("every write starts immediately", "db.go", [('q.Set("_txlock", "immediate")', 'q.Set("_txlock", "deferred")')], "TestPrepareStartsWithTheDatabaseWriteLock"),
    ("pool bounded", "db.go", [("db.SetMaxOpenConns(1)", "db.SetMaxOpenConns(2)")], "TestDurabilityProfileAppliesToReplacementConnections"),
    # Weaken both DSN and its startup verification so the independent
    # profile test, rather than a redundant startup check, must catch it.
    ("FULL synchronization on replacement connections", "db.go", [('"synchronous(FULL)"', '"synchronous(NORMAL)"'), ('"synchronous": 2', '"synchronous": 1')], "TestDurabilityProfileAppliesToReplacementConnections"),
    ("WAL on replacement connections", "db.go", [('"journal_mode(WAL)"', '"journal_mode(DELETE)"'), ('mode != "wal"', 'mode != "delete"')], "TestDurabilityProfileAppliesToReplacementConnections"),
    ("epoch enforced", "commands.go", [("if epoch != s.identity.Epoch {", "if false {")], "TestEveryMutationChecksTheEpochAndConflictingInputsAreAtomic"),
    ("same number requires identical metadata", "commands.go", [("if !sameCommand(old.Command, c) {", "if !sameCommand(old.Command, c) && false {")], "TestEveryMutationChecksTheEpochAndConflictingInputsAreAtomic"),
    ("old intent never gets another permit", "commands.go", [("receipt.Entry = old\n\t\t\treturn nil", "receipt.Entry = old\n\t\t\texecute = true\n\t\t\treturn nil")], "TestCommittedIntentSurvivesReopenWithoutAnotherPermit"),
    ("high-water mark blocks cleaned commands", "commands.go", [("if c.Seq <= high {", "if false {")], "TestCompletedResultAndHighWaterSurviveCleanupAndReopen"),
    ("retained command identity unique", "commands.go", [("if reused != 0 {", "if false {")], "TestEveryMutationChecksTheEpochAndConflictingInputsAreAtomic"),
    ("journal entry bound enforced", "commands.go", [("if count >= MaxEntries {", "if count > MaxEntries {")], "TestJournalLimitAndPhysicalFullNeverDropAnIntent"),
    ("journal never guesses expiry from wall clock", "commands.go", [("execute = true", "execute = c.Deadline.After(time.Now()); if !execute { receipt.Result = Result{State: Failed, Reason: \"expired\"} }")], "TestIntentDoesNotClaimAnOutcomeFromWallClockTime"),
    ("failed intent commit returns no receipt", "commands.go", [("return Receipt{}, err\n\t} // a failed/ambiguous commit", "return receipt, nil\n\t} // a failed/ambiguous commit")], "TestWriteFailureAndAmbiguousCommitNeverGrantAPermit"),
    ("permit belongs to this process handle", "commands.go", [("permit.store != s", "false")], "TestResultsAreImmutableAndPermitsCannotSurviveReopen"),
    ("known result immutable", "commands.go", [("if e.State != NeedsCheck {", "if false {")], "TestResultsAreImmutableAndPermitsCannotSurviveReopen"),
    ("settled intent cannot be completed", "commands.go", [("if e.Confirmed {", "if false {")], "TestASettledIntentCannotBeCompletedAndWrongReferencesCannotBeConfirmed"),
    ("uncertain intent stops high-water advancement", "commands.go", [("if state != Applied && state != Failed {", "if false {")], "TestHighWaterNeverJumpsOverAnUnknownOrMissingResult"),
    ("confirmation requires matching result", "commands.go", [("e.Ref != ref || e.Result != result", "e.Ref != ref")], "TestResultsAreImmutableAndPermitsCannotSurviveReopen"),
    ("confirmation requires matching command", "commands.go", [("e.Ref != ref || e.Result != result", "e.Result != result")], "TestASettledIntentCannotBeCompletedAndWrongReferencesCannotBeConfirmed"),
    ("stale floor cannot discard needed results", "commands.go", [("if floor < previous {", "if false {")], "TestFloorRetainsNeedsCheckResultsAndNeverInventsAnOutcome"),
    ("floor never lowers completed high-water mark", "commands.go", [("high_water=max(high_water,?-1)", "high_water=?-1")], "TestHighWaterNeverJumpsOverAnUnknownOrMissingResult"),
    ("needs_check retains a previously confirmed result", "commands.go", [("UPDATE commands SET confirmed=0 WHERE seq=?", "UPDATE commands SET confirmed=1 WHERE seq=?")], "TestFloorRetainsNeedsCheckResultsAndNeverInventsAnOutcome"),
    ("floor references match journal identities", "commands.go", [("if e.Ref != ref {\n\t\t\t\treturn ErrConflict", "if e.Ref != ref && false {\n\t\t\t\treturn ErrConflict")], "TestEveryMutationChecksTheEpochAndConflictingInputsAreAtomic"),
    ("purge needs confirmation", "commands.go", [("DELETE FROM commands WHERE confirmed=1 AND seq<=", "DELETE FROM commands WHERE seq<=")], "TestResultsAreImmutableAndPermitsCannotSurviveReopen"),
    ("purge never removes results above the mark", "commands.go", [("DELETE FROM commands WHERE confirmed=1 AND seq<=(SELECT high_water FROM metadata WHERE singleton=1)", "DELETE FROM commands WHERE confirmed=1")], "TestHighWaterNeverJumpsOverAnUnknownOrMissingResult"),
    ("reconciliation never guesses uncertain outcomes", "commands.go", [("if e.State == Applied || e.State == Failed {", "if true {")], "TestFloorRetainsNeedsCheckResultsAndNeverInventsAnOutcome"),
    ("command kind validated", "commands.go", [("!kindPattern.MatchString(c.Kind)", "false")], "TestInvalidInputNeverChangesState"),
    ("deadline does not wrap Unix nanoseconds", "commands.go", [("!time.Unix(0, nanos).Equal(c.Deadline)", "false")], "TestInvalidInputNeverChangesState"),
    ("references validated before floor updates", "commands.go", [("if floor < 1 || !validRefs(epoch, waiting) {", "if floor < 1 {")], "TestInvalidInputNeverChangesState"),
]


def main():
    chosen = [c for c in CASES if os.environ.get("MIMAS_AGENT_MUTATION_FILTER", "") in c[0]]
    if not chosen:
        raise SystemExit("no mutation cases selected")
    source = ROOT / "agent" / "journal"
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
                args = [os.environ.get("GO_BIN", "go"), "test", "-count=1", "-run", "^"+test+"$", "./agent/journal"]
                baseline = subprocess.run(args, cwd=target, env=env, capture_output=True, text=True, timeout=300)
                if baseline.returncode:
                    raise SystemExit("baseline failed: " + name + "\n" + baseline.stdout + baseline.stderr)
                path = target / "agent" / "journal" / file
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
    print(f"{len(chosen)-len(failed)}/{len(chosen)} agent journal mutations caught", flush=True)
    if failed:
        raise SystemExit("survived or invalid: " + ", ".join(failed))


if __name__ == "__main__":
    main()
