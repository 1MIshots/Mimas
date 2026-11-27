"""Run selected safety mutations in disposable source copies; age is required."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[2]
GO = os.environ.get("GO_BIN", "go")
CASES = [
    ("exact uint64 identity", "a0-06-quota", "recovery.go",
     "batchKey{k.Node, k.Epoch, k.Seq}",
     "batchKey{k.Node, uint64(float64(k.Epoch)), uint64(float64(k.Seq))}",
     "TestRestorePreservesLargeBatchIdentity"),
    ("truncated history blocks restore", "a0-06-quota", "recovery.go",
     "if inv.HistoryTruncated {", "if inv.HistoryTruncated && false {",
     "TestReconcileCannotHideTruncatedClosedHistory"),
    ("inventory applies atomically", "a0-06-quota", "recovery.go",
     "candidate := make(map[LeaseID]*Lease, len(l.leases))", "candidate := l.leases",
     "TestFailedReconcileDoesNotPartiallyApplyInventory"),
    ("external ciphertext digest", "a0-06-restore", "restore.go",
     "|| !bytes.Equal(hash.Sum(nil), digest)", "|| (!bytes.Equal(hash.Sum(nil), digest) && false)",
     "TestValidCiphertextReplacementCannotChangeTrustedBackup"),
    ("age must authenticate final chunk", "a0-06-restore", "restore.go",
     "if err != nil || closeErr != nil {", "if (err != nil && false) || closeErr != nil {",
     "TestAuthenticationFailureLeavesNoRestoredFiles"),
    ("manifest checksums", "a0-06-restore", "restore.go",
     "if manifest.Files[name] != hex.EncodeToString(sum[:]) {",
     "if manifest.Files[name] != hex.EncodeToString(sum[:]) && false {",
     "TestAuthenticatedButInvalidArchiveIsRejected/wrong_checksum"),
    ("recovery marker", "a0-06-restore", "restore.go",
     '}{"recovery", manifest.ControlEpoch}', '}{"active", manifest.ControlEpoch}',
     "TestBothOfflineRecipientsRestoreIntoRecovery"),
]


def check(directory, package, pattern):
    return subprocess.run(
        [GO, "test", "./spikes/" + package, "-run", pattern, "-count=1"],
        cwd=directory, env=dict(os.environ, MIMAS_AGE_REQUIRED="1"),
        text=True, capture_output=True, timeout=120)


def main():
    failures = 0
    for name, package, filename, original, replacement, pattern in CASES:
        with tempfile.TemporaryDirectory(prefix="mimas-mutation-") as directory:
            target = Path(directory)
            shutil.copyfile(ROOT / "go.mod", target / "go.mod")
            for dependency in ("a0-06-restore", "a0-06-quota"):
                shutil.copytree(ROOT / "spikes" / dependency, target / "spikes" / dependency,
                                ignore=shutil.ignore_patterns("__pycache__"))
            baseline = check(target, package, pattern)
            if baseline.returncode:
                raise SystemExit("baseline failed for " + name + "\n" + baseline.stdout + baseline.stderr)
            path = target / "spikes" / package / filename
            source = path.read_text()
            if source.count(original) != 1:
                raise SystemExit("mutation anchor is not unique: " + name)
            path.write_text(source.replace(original, replacement))
            result = check(target, package, pattern)
            output = result.stdout + result.stderr
            if "[build failed]" in output:
                raise SystemExit("invalid mutation (build failure): " + name + "\n" + output)
            caught = result.returncode != 0 and "--- FAIL:" in output
            print(("CAUGHT " if caught else "SURVIVED ") + name, flush=True)
            failures += not caught
    raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    main()
