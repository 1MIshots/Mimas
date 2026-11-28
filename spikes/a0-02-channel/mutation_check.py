"""Verify channel safety and compatibility regressions in disposable copies."""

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
    ("previous wire version remains supported", "protocol.go", "./spikes/a0-02-channel",
     "return version == ProtocolVersion || version == PreviousProtocolVersion",
     "return version == ProtocolVersion", "TestPanelNWithUnmodifiedPreviousNode"),
    ("heartbeat epoch and version are bound", "health.go", "./spikes/a0-02-channel",
     "if env.ProtocolVersion != version || !supportedVersion(version) || env.ControlEpoch != p.cfg.Epoch {",
     "if false {", "TestHeartbeatCannotImpersonateOrRefreshWrongEpoch"),
    ("heartbeat replay cannot refresh liveness", "health.go", "./spikes/a0-02-channel",
     "if !status.IssuedAt.IsZero() && !env.IssuedAt.After(status.IssuedAt) {",
     "if false && !status.IssuedAt.IsZero() && !env.IssuedAt.After(status.IssuedAt) {",
     "TestHeartbeatTTLAndReplay"),
    ("clock drift is reported unreliable", "health.go", "./spikes/a0-02-channel",
     "reliable := skew <= p.cfg.MaxClockSkew && skew >= -p.cfg.MaxClockSkew",
     "reliable := true", "TestHeartbeatClockDriftIsDistinctFromLiveness"),
    ("capability rejection precedes sequence allocation", "panel.go", "./spikes/a0-02-channel",
     "if peer, known := p.peers[nodeID]; known && !peer.commands[kind] {",
     "if peer, known := p.peers[nodeID]; known && false && !peer.commands[kind] {",
     "TestCapabilitiesRejectBeforeAllocatingSequence"),
    ("heartbeat expires offline", "health.go", "./spikes/a0-02-channel",
     "age <= p.cfg.HeartbeatTimeout", "true", "TestHeartbeatTTLAndReplay"),
    ("access digest binds content", "health.go", "./spikes/a0-02-channel",
     "canonical[id] = strings.ToLower(digest)", "canonical[id] = strings.Repeat(\"0\", 64)",
     "TestNormalizedAccessHashBindsContentAndOrder"),
    ("busy handler does not block heartbeat", "agent.go", "./spikes/a0-02-channel",
     "func (a *Agent) statusSnapshot() NodeState {",
     "func (a *Agent) statusSnapshot() NodeState {\n a.operationMu.Lock(); defer a.operationMu.Unlock()",
     "TestHeartbeatCanReadApplyingStateWhileHandlerIsBusy"),
    ("clock estimate accounts for session age", "client.go", "./spikes/a0-02-channel",
     "session.ServerTime.Add(time.Since(session.receivedAt))", "session.ServerTime",
     "TestHeartbeatSkewDoesNotGrowWithSessionAge"),
    ("pending incompatible command stays queued", "health.go", "./spikes/a0-02-channel",
     "if !contract.commands[command.Command.Kind] {", "if false && !contract.commands[command.Command.Kind] {",
     "TestPendingUnsupportedCommandDoesNotReachNode"),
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
