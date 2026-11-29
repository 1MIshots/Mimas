"""Weaken accounting-journal guards only in disposable source copies.

Each mutation must make its named tests fail; a baseline run must pass first.
Known blind spots are listed separately and reported, never counted as caught.
"""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
GO = os.environ.get("GO_BIN", "go")
SIM = "TestSimulationNeitherLosesNorDoubleCountsBytes"
CASES = [
    ("durable before visible", "journal.go",
     "\tif err := j.store.Save(data); err != nil {\n\t\treturn err\n\t}\n\tj.state = next",
     "\tj.state = next\n\tif err := j.store.Save(data); err != nil {\n\t\treturn err\n\t}",
     "TestFailedSaveDoesNotAdvanceLastSeenOrSequence"),
    ("error after rename stays invisible", "journal.go",
     "\tif err := j.store.Save(data); err != nil {\n\t\treturn err\n\t}\n\tj.state = next",
     "\tj.state = next\n\tif err := j.store.Save(data); err != nil {\n\t\treturn err\n\t}",
     "TestErrorAfterRenameNeitherDuplicatesNorLosesASequence"),
    ("counter regression refused", "journal.go",
     "if cur.Up < prev.Up || cur.Down < prev.Down {", "if false {",
     "TestCounterRegressionOrMissingCounterInOneInstanceIsRefused"),
    ("absent counter is not zero", "journal.go",
     "if _, ok := r.Users[u]; !ok {", "if _, ok := r.Users[u]; !ok && false {",
     "TestCounterRegressionOrMissingCounterInOneInstanceIsRefused"),
    ("new instance opens epoch", "journal.go", "\tnext.Epoch++\n", "\tnext.Epoch += 0\n",
     "TestNewInstanceStartsEpochAndMarksEveryAuthorizedUserLost"),
    ("lost marker per served user", "journal.go",
     "lost = append(lost, next.issue(u, KindLost, Counters{}, next.LastSeen[u]))", "_ = u",
     "TestNewInstanceStartsEpochAndMarksEveryAuthorizedUserLost|" + SIM),
    ("revoking implies authorized", "journal.go", "if !s.Authorized[u] {", "if !s.Authorized[u] && false {",
     "TestDecodeRejectsInconsistentState"),
    ("last-seen restarts with instance", "journal.go",
     "\tnext.LastSeen = map[string]Counters{}\n", "\tnext.LastSeen = copyMap(next.LastSeen)\n",
     "TestNewInstanceStartsEpochAndMarksEveryAuthorizedUserLost"),
    ("re-add waits for final", "journal.go",
     "if j.state.Revoking[user] {\n\t\treturn ErrRevokePending", "if false {\n\t\treturn ErrRevokePending",
     "TestRevokeMustFinishBeforeReaddOrRestart"),
    ("restart excludes revoking user", "journal.go", "if j.state.Revoking[u] {", "if false {",
     "TestRevokeMustFinishBeforeReaddOrRestart"),
    ("final requires persisted revoke", "journal.go",
     "if !j.state.Revoking[user] {\n\t\treturn Batch{}, ErrNotRevoking", "if false {\n\t\treturn Batch{}, ErrNotRevoking",
     "TestRevokeMustFinishBeforeReaddOrRestart"),
    ("counterless final invents no counter", "journal.go", "if present { //", "if true { //",
     "TestFinalIsAlwaysRecordedEvenWithoutNewBytes|" + SIM),
    ("bounded queue", "journal.go",
     "if len(j.state.Pending) >= j.MaxPending {\n\t\treturn nil, ErrBacklog", "if false {\n\t\treturn nil, ErrBacklog",
     "TestBacklogRefusesWithoutLosingBytes"),
    ("empty queue progresses", "journal.go",
     "if len(j.state.Pending) >= j.MaxPending {\n\t\treturn nil, ErrBacklog",
     "if len(j.state.Pending)+len(r.Users) > j.MaxPending {\n\t\treturn nil, ErrBacklog",
     "TestEmptyQueueAlwaysAcceptsOneReading"),
    ("ack drops only confirmed", "journal.go", "if b.Seq > seq {", "if b.Seq > seq+1 {",
     "TestAckRemovesOnlyConfirmedBatchesDurably"),
    ("ack beyond issued refused", "journal.go", "if seq >= j.state.NextSeq {", "if false {",
     "TestAckRemovesOnlyConfirmedBatchesDurably"),
    ("state checksum", "journal.go", "if hex.EncodeToString(sum[:]) != e.SHA256 {", "if hex.EncodeToString(sum[:]) != e.SHA256 && false {",
     "TestChecksumDetectsValidLookingCounterEdit"),
    ("pending order validated", "journal.go",
     "if b.Node != s.Node || b.Seq <= previous || b.Seq >= s.NextSeq {",
     "if (b.Node != s.Node || b.Seq <= previous || b.Seq >= s.NextSeq) && false {",
     "TestDecodeRejectsInconsistentState"),
    ("panel advances only in order", "panel.go", "\t\tp.acked[b.Node] = b.Seq\n", "\t\t_ = b\n",
     "TestPanelIngestIsIdempotentInOrderAndChained"),
    ("panel conflict", "panel.go", "if p.records[b.Node][b.Seq] != b {", "if false {",
     "TestPanelIngestIsIdempotentInOrderAndChained"),
    ("panel duplicate not re-applied", "panel.go",
     "\t\t\tcontinue\n\t\t}\n\t\tif b.Seq != acked+1 {", "\t\t}\n\t\tif b.Seq != acked+1 && b.Seq > acked {",
     "TestPanelIngestIsIdempotentInOrderAndChained"),
    ("panel cumulative chain", "panel.go",
     "b.CumUp != last.Up+b.Up || b.CumDown != last.Down+b.Down",
     "(b.CumUp != last.Up+b.Up || b.CumDown != last.Down+b.Down) && false",
     "TestPanelIngestIsIdempotentInOrderAndChained"),
    ("panel waits for gap", "panel.go", "if b.Seq != acked+1 {", "if false {",
     "TestPanelIngestIsIdempotentInOrderAndChained"),
    ("lost marks uncertain", "panel.go", "\t\t\tp.Uncertain[b.User] = true\n", "\t\t\t_ = b\n",
     "TestPanelIngestIsIdempotentInOrderAndChained|" + SIM),
    ("atomic replace survives kill", "store.go", "func (f FileStore) Save(data []byte) error {\n",
     "func (f FileStore) Save(data []byte) error {\n\tif true {\n\t\treturn os.WriteFile(f.Path, data, 0o600)\n\t}\n",
     "TestProcessKillNeverTearsDurableState"),
    ("statsquery strict JSON", "xray.go", "if err := strictUnmarshal(data, &response); err != nil {",
     "if err := json.Unmarshal(data, &response); err != nil {", "TestParseXrayStatsRejectsAmbiguousCounters"),
    ("statsquery user counter names", "xray.go",
     'len(parts) != 4 || parts[0] != "user" || parts[1] == "" || parts[2] != "traffic"', "len(parts) != 4",
     "TestParseXrayStatsRejectsAmbiguousCounters"),
    ("statsquery int64 bound", "xray.go", "if value > math.MaxInt64 {", "if value > math.MaxUint64-1 {",
     "TestParseXrayStatsRejectsAmbiguousCounters"),
    ("statsquery duplicate", "xray.go", "if present[user].up {", "if present[user].up && false {",
     "TestParseXrayStatsRejectsAmbiguousCounters"),
    ("statsquery both directions", "xray.go", "if !s.up || !s.down {", "if (!s.up || !s.down) && false {",
     "TestParseXrayStatsRejectsAmbiguousCounters"),
    ("statsquery omitted value is zero", "xray.go", "		return 0, nil // omitted protobuf zero",
     "		return 1, nil // omitted protobuf zero", "TestParseXrayStatsIsExact"),
    ("panel file checksum", "xray.go", "if hex.EncodeToString(sum[:]) != file.SHA256 {",
     "if hex.EncodeToString(sum[:]) != file.SHA256 && false {", "TestPanelFileChecksumCatchesConsistentLookingEdit"),
    ("panel file must replay fully", "xray.go", "if err != nil || ack != uint64(len(batches)) {", "if err != nil {",
     "TestPanelFileWithGapDoesNotReplay"),
    ("directory fsync error reported", "store.go", "\treturn syncDir(dir)\n}", "\t_ = syncDir(dir)\n\treturn nil\n}",
     "TestFileStoreReportsDirectoryFsyncFailureAfterRename"),
    ("boot clock governs within one boot", "lease.go", "remaining = l.ReceivedBoot + l.TTL - now.Boot",
     "remaining = wallDeadline.Sub(now.Wall)", "TestWallClockGoingBackwardsCannotExtendTheLease"),
    ("wall clock only shortens", "lease.go", "remaining = min(remaining, wallDeadline.Sub(now.Wall))",
     "remaining = min(remaining, remaining)", "TestWallClockGoingForwardOnlyShortensTheLease"),
    ("wall before receipt is unusable", "lease.go", "wallUsable := now.WallSynced && !now.Wall.Before(l.ReceivedWall)",
     "wallUsable := now.WallSynced", "TestAfterRebootOnlyASynchronizedWallClockCounts"),
    ("reboot without synchronized clock expires", "lease.go", "\tcase wallUsable:\n", "\tcase true:\n",
     "TestAfterRebootOnlyASynchronizedWallClockCounts"),
    ("boot clock regression expires", "lease.go", "if sameBoot && now.Boot < l.ReceivedBoot {", "if false {",
     "TestBootClockRegressionInTheSameBootExpires"),
    ("panel deadline governs", "lease.go", "wallDeadline := l.Expires", "wallDeadline := l.ReceivedWall.Add(l.TTL)",
     "TestPanelDeadlineEarlierThanTTLGoverns"),
    ("warning at half TTL", "lease.go", "case remaining <= l.TTL/2:", "case remaining <= l.TTL/4:",
     "TestLeaseFollowsTheBootClockAndWarnsAtHalfTTL"),
    ("unsynchronized clock refused", "lease.go", 'case !now.WallSynced || now.BootID == "":', 'case now.BootID == "":',
     "TestNewLeaseRefusesUntrustedClockPastDeadlineAndSkew"),
    ("past deadline refused", "lease.go", "case !now.Wall.Before(expires):", "case false:",
     "TestNewLeaseRefusesUntrustedClockPastDeadlineAndSkew"),
    ("clock skew refused", "lease.go", "case expires.After(now.Wall.Add(ttl + MaxClockSkew)):", "case false:",
     "TestNewLeaseRefusesUntrustedClockPastDeadlineAndSkew"),
    ("older entitlement refused", "lease.go", "ok && l.Version < old.Version", "ok && l.Version < old.Version && false",
     "TestJournalLeasesAreDurableVersionedAndBlockedDuringRevoke"),
    ("no lease during revoke", "lease.go", "if j.state.Revoking[l.User] {", "if false {",
     "TestJournalLeasesAreDurableVersionedAndBlockedDuringRevoke"),
    ("servable excludes revoking", "lease.go", "if !j.state.Revoking[u] && j.leaseUsable(u, now) {",
     "if j.leaseUsable(u, now) {", "TestServableUsersExcludeARevokingUserWithAValidLease"),
    ("authorize requires lease", "lease.go", "if !j.leaseUsable(user, now) {\n\t\treturn ErrLeaseExpired",
     "if false {\n\t\treturn ErrLeaseExpired", "TestAuthorizeRequiresAValidLease"),
    ("valid lease is not revoked", "lease.go", "if j.leaseUsable(user, now) {\n\t\treturn ErrLeaseValid",
     "if false {\n\t\treturn ErrLeaseValid", "TestExpiryRecordsEventAndRevokeIntentInOneCommit"),
    ("expiry event recorded", "lease.go", "Event{Kind: EventLeaseExpired,", 'Event{Kind: "",',
     "TestExpiryRecordsEventAndRevokeIntentInOneCommit"),
    ("event log bounded", "lease.go", "if len(next.Events) > maxEvents {", "if false {", "TestEventLogIsBounded"),
    ("leases copied before commit", "journal.go", "c.Leases = copyMap(s.Leases)", "c.Leases = s.Leases",
     "TestFailedLeaseInstallStaysInvisible"),
    ("uptime two decimals", "lease.go", "len(fraction) != 2", "len(fraction) == 0", "TestParseUptimeIsExactToHundredths"),
    ("engine file holds only servable users", "lease.go", "for _, u := range j.ServableUsers(now) {\n\t\tremaining",
     "for _, u := range j.Authorized() {\n\t\tremaining", "TestEngineLeaseFileHoldsOnlyServableUsersOnTheBootClock"),
    ("reboot rebinds to the new boot clock", "lease.go", "l.ReceivedBoot = now.Boot - now.Wall.Sub(l.ReceivedWall)",
     "l.ReceivedBoot = now.Boot", "TestRebootRebindsLeaseToTheNewBootClockSoWallSetbackCannotExtend"),
    ("rebinding is durable", "lease.go", "\tif changed {\n", "\tif changed && false {\n",
     "TestRebootRebindsLeaseToTheNewBootClockSoWallSetbackCannotExtend"),
    ("engine file needs a boot identity", "lease.go", "if now.BootID == \"\" {\n\t\treturn nil, ErrClockUntrusted",
     "if false {\n\t\treturn nil, ErrClockUntrusted", "TestRebootWithoutSynchronizedClockWritesNoLease"),
    ("create never overwrites", "store.go", "os.O_WRONLY|os.O_CREATE|os.O_EXCL", "os.O_WRONLY|os.O_CREATE|os.O_TRUNC",
     "TestFileStoreRefusesMissingDuplicateAndCorruptState"),
]
# Not detectable by process-level tests; reported as uncaught by design.
BLIND = [
    ("fsync of temporary file", "store.go", "\tif err := tmp.Sync(); err != nil {\n\t\ttmp.Close()\n\t\treturn err\n\t}\n", "",
     "power loss is not simulated; a killed process still leaves page-cache data"),
]


def run(directory, pattern):
    return subprocess.run([GO, "test", "./spikes/a0-06-journal", "-run", "^(" + pattern + ")$", "-count=1"],
                          cwd=directory, text=True, capture_output=True, timeout=300)


def mutate(name, filename, original, replacement, pattern):
    with tempfile.TemporaryDirectory(prefix="mimas-journal-mutation-") as directory:
        target = Path(directory)
        shutil.copyfile(ROOT / "go.mod", target / "go.mod")
        shutil.copytree(ROOT / "spikes" / "a0-06-journal", target / "spikes" / "a0-06-journal",
                        ignore=shutil.ignore_patterns("__pycache__", "*.py"))
        baseline = run(target, pattern)
        if baseline.returncode:
            raise SystemExit("baseline failed for " + name + "\n" + baseline.stdout + baseline.stderr)
        path = target / "spikes" / "a0-06-journal" / filename
        source = path.read_text(encoding="utf-8")
        if source.count(original) != 1:
            raise SystemExit("nonunique mutation anchor: " + name)
        path.write_text(source.replace(original, replacement), encoding="utf-8", newline="\n")
        mutated = run(target, pattern)
        output = mutated.stdout + mutated.stderr
        compiled = "[build failed]" not in output and "setup failed" not in output
        return mutated.returncode != 0 and compiled and "--- FAIL" in output, output


def main():
    for name, filename, original, replacement, pattern in CASES:
        caught, output = mutate(name, filename, original, replacement, pattern)
        if not caught:
            raise SystemExit("SURVIVED or invalid: " + name + "\n" + output)
        print("CAUGHT " + name, flush=True)
    for name, filename, original, replacement, reason in BLIND:
        caught, _ = mutate(name, filename, original, replacement,
                           "TestProcessKillNeverTearsDurableState|TestFileStoreRefusesMissingDuplicateAndCorruptState")
        print(("CAUGHT " if caught else "NOT CAUGHT (known blind spot) ") + name + ": " + reason, flush=True)
    print(f"{len(CASES)} mutations caught; {len(BLIND)} blind spots reported")


if __name__ == "__main__":
    main()
