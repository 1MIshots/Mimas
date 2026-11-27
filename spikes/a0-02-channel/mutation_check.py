"""Verify source-binding and pinning regressions in disposable source copies."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[2]
GO = os.environ.get("GO_BIN", "go")
CASES = [
    ("explicit dialer respected", "client.go", "./spikes/a0-02-channel",
     "if dialer != nil {", "if dialer != nil && false {",
     "TestEnrollmentUsesProvidedDialerAndKeepsTokenOnBindFailure"),
    ("pin checked before token is sent", "client.go", "./spikes/a0-02-channel",
     "transport.DialContext = dialer.DialContext",
     "transport.DialContext = dialer.DialContext\n"
     "transport.TLSClientConfig.VerifyPeerCertificate = func([][]byte, [][]*x509.Certificate) error { return nil }",
     "TestBoundEnrollmentStillChecksPinBeforeSendingToken"),
    ("control sockets keep the selected source", "cmd/mimas-channel-probe/main.go",
     "./spikes/a0-02-channel/cmd/mimas-channel-probe",
     "connection, err := dialer.DialContext(ctx, network, address)",
     "connection, err := (&net.Dialer{Timeout: 10 * time.Second}).DialContext(ctx, network, address)",
     "TestProbeCanBindSourceAddress"),
]


def run(directory, package, pattern):
    return subprocess.run([GO, "test", package, "-run", "^" + pattern + "$", "-count=1"],
                          cwd=directory, capture_output=True, text=True, timeout=120)


def main():
    for name, filename, package, original, replacement, pattern in CASES:
        with tempfile.TemporaryDirectory(prefix="mimas-channel-mutation-") as directory:
            target = Path(directory)
            shutil.copyfile(ROOT / "go.mod", target / "go.mod")
            shutil.copytree(ROOT / "spikes/a0-02-channel", target / "spikes/a0-02-channel",
                            ignore=shutil.ignore_patterns("__pycache__"))
            baseline = run(target, package, pattern)
            if baseline.returncode:
                raise SystemExit("baseline failed: " + name + "\n" + baseline.stdout + baseline.stderr)
            path = target / "spikes/a0-02-channel" / filename
            source = path.read_text()
            if source.count(original) != 1:
                raise SystemExit("mutation anchor is not unique: " + name)
            path.write_text(source.replace(original, replacement))
            mutated = run(target, package, pattern)
            output = mutated.stdout + mutated.stderr
            if "[build failed]" in output:
                raise SystemExit("invalid mutation: " + name + "\n" + output)
            if mutated.returncode == 0 or "--- FAIL:" not in output:
                raise SystemExit("SURVIVED " + name)
            print("CAUGHT " + name, flush=True)


if __name__ == "__main__":
    main()
