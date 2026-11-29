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
    ("finite request timeout is respected", "stream_recovery.go", "./spikes/a0-02-channel",
     "return c.RequestTimeout", "return 24 * time.Hour", "TestFiniteControlRequestHasOwnDeadline"),
    ("silent stream deadline triggers reconnect", "stream_recovery.go", "./spikes/a0-02-channel",
     "if pending != nil {", "if false && pending != nil {", "TestSilentStreamIsClosedByHeartbeatDeadline"),
    ("receipt binds stream nonce and epoch", "stream_recovery.go", "./spikes/a0-02-channel",
     "if pending == nil || receipt.CorrelationID != pending.MessageID || receipt.ControlEpoch != pending.ControlEpoch {",
     "if pending == nil || receipt.CorrelationID == \"\" {", "TestReceiptMustMatchNonceAndEpoch"),
    ("stream in-flight window is bounded", "panel.go", "./spikes/a0-02-channel",
     "if inFlight >= streamCommandWindow {", "if false && inFlight >= streamCommandWindow {",
     "TestStreamWindowStopsDeliveryBeforeAck"),
    ("receipt reader stays independent of handler", "stream_recovery.go", "./spikes/a0-02-channel",
     "commands := make(chan Envelope, streamCommandWindow)", "commands := make(chan Envelope)",
     "TestHeartbeatReceiptsContinueWhileHandlerIsBlocked"),
    ("heartbeat receipt capability is required", "client.go", "./spikes/a0-02-channel",
     "if !hasCapability(selected.Capabilities, heartbeatReceiptCapability) {",
     "if false && !hasCapability(selected.Capabilities, heartbeatReceiptCapability) {",
     "TestPeerMustNegotiateHeartbeatReceipts"),
    ("timeout retires stale TCP connection", "client.go", "./spikes/a0-02-channel/cmd/mimas-channel-soak",
     "c.retirePool()", "// mutation: retain stale pooled connection",
     "TestShortSoakIncludesBlackholeAndLostACK"),
    ("offline queue gets fresh delivery timestamp", "panel.go", "./spikes/a0-02-channel",
     "env.IssuedAt = p.cfg.Now().UTC()", "// mutation: keep stale enqueue time",
     "TestOldQueuedCommandUsesFreshDeliveryEnvelope"),
    ("delivery cannot extend original deadline", "panel.go", "./spikes/a0-02-channel",
     "env.IssuedAt = p.cfg.Now().UTC()",
     "env.IssuedAt = p.cfg.Now().UTC()\n if env.Command != nil { env.Command.Deadline = p.cfg.Now().Add(p.cfg.CommandTTL) }",
     "TestFreshDeliveryDoesNotExtendOriginalCommandDeadline"),
    ("retirement closes active owned socket", "client_pool.go", "./spikes/a0-02-channel",
     "for _, connection := range connections {\n\t\tconnection.Close()\n\t}",
     "for _, connection := range connections { _ = connection }",
     "TestRetirePoolClosesActiveSocketWithoutChangingPublicClient"),
    ("retired pool refuses late dial", "client_pool.go", "./spikes/a0-02-channel",
     "if pool.closed {", "if false && pool.closed {", "TestRetiredPoolRefusesLateDialCompletion"),
    ("old v2 reader receives no unnegotiated frame", "panel.go", "./spikes/a0-02-channel",
     "if env.Type == TypeHeartbeat && contract.heartbeatReceipts {", "if env.Type == TypeHeartbeat {",
     "TestPreviousV2PeerWithoutReceiptCapabilityStillWorks"),
    ("stream frame bounded before typed decoding", "wire.go", "./spikes/a0-02-channel",
     "if len(data) >= maxEnvelopeBytes {", "if false && len(data) >= maxEnvelopeBytes {",
     "TestNodeStreamRejectsOversizedEnvelopeBeforeExecution"),
    ("outbound frame rejected before write", "wire.go", "./spikes/a0-02-channel",
     "data, err := json.Marshal(value)\n\tif err != nil {\n\t\treturn nil, err\n\t}\n\tif len(data) > limit {",
     "data, err := json.Marshal(value)\n\tif err != nil {\n\t\treturn nil, err\n\t}\n\tif false && len(data) > limit {",
     "TestEnvelopeWriterRefusesBeforeWriting"),
    ("finite request counts trailing bytes", "wire.go", "./spikes/a0-02-channel",
     "data, err := io.ReadAll(io.LimitReader(reader, int64(limit)+1))\n\tif err != nil {\n\t\treturn err\n\t}\n\tif len(data) > limit {",
     "data, err := io.ReadAll(io.LimitReader(reader, int64(limit)+1))\n\tif err != nil {\n\t\treturn err\n\t}\n\tif false && len(data) > limit {",
     "TestPollRequestRejectsOversizedTrailingBytesBeforeMutation"),
    ("enrollment refuses a second JSON value", "wire.go", "./spikes/a0-02-channel",
     "return json.Unmarshal(data, target)\n}\n\nfunc wireRequestError", "return json.NewDecoder(bytes.NewReader(data)).Decode(target)\n}\n\nfunc wireRequestError",
     "TestEnrollmentTrailingJSONDoesNotConsumeToken"),
    ("poll count bounded before typed batch allocation", "wire.go", "./spikes/a0-02-channel",
     "if len(out) >= maxPollEnvelopes {", "if false && len(out) >= maxPollEnvelopes {",
     "TestPollBatchCountRefusedBeforeAnyApplication"),
    ("panel stream uses bounded reader", "panel.go", "./spikes/a0-02-channel",
     "dec := newEnvelopeDecoder(r.Body)", "dec := json.NewDecoder(r.Body)",
     "TestPanelStream(RejectsOversizedHello|OversizedAckCannotCompleteCommand)"),
    ("enqueue reserves serialized envelope space", "panel.go", "./spikes/a0-02-channel",
     "encoded, err := marshalWithinLimit(worst, maxEnvelopeBytes)\n\tif err != nil {",
     "encoded, err := marshalWithinLimit(worst, maxEnvelopeBytes)\n\tif false && err != nil {",
     "TestEnqueueRefusesOversizedCommandBeforeSequence"),
    ("payload checksum binds transmitted JSON bytes", "panel.go", "./spikes/a0-02-channel",
     "payload, err := json.Marshal(payload)", "payload, err := payload, error(nil)",
     "TestEnqueuedJSONChecksumSurvivesWireEncoding"),
    ("poll reply respects byte budget", "panel.go", "./spikes/a0-02-channel",
     "marshalWithinLimit(pollResponse{Commands: candidate}, maxPollReplyBytes)",
     "marshalWithinLimit(pollResponse{Commands: candidate}, 64<<20)",
     "TestBoundedPollingDrainsQueueWithoutStrandingCommands/bytes"),
    ("oversized peer does not cause reconnect loop", "client.go", "./spikes/a0-02-channel",
     " || errors.Is(err, ErrMessageTooLarge)", "",
     "TestRunStopsOnOversizeInsteadOfRetrying"),
    ("oversized local Hello never reaches HTTP", "client.go", "./spikes/a0-02-channel",
     "marshalWithinLimit(c.hello(), 64<<10)", "marshalWithinLimit(c.hello(), 1<<30)",
     "TestOversizedLocalHelloRefusedBeforeHTTP"),
    ("oversized enrollment never reaches dial", "client.go", "./spikes/a0-02-channel",
     "marshalWithinLimit(enrollRequest{Token: token, CSR: csr}, 16<<10)",
     "marshalWithinLimit(enrollRequest{Token: token, CSR: csr}, 1<<30)",
     "TestOversizedEnrollmentRefusedBeforeDial"),
    ("first message has a body deadline", "resources.go", "./spikes/a0-02-channel",
     "controller.SetReadDeadline(time.Now().Add(p.cfg.Limits.BodyReadTimeout))", "controller.SetReadDeadline(time.Time{})",
     "TestSlowFirstMessageHasServerDeadline"),
    ("socket cap includes incomplete TLS", "resources.go", "./spikes/a0-02-channel",
     "if listener.active.Add(1) > listener.maximum {", "if listener.active.Add(1) > 1<<30 {",
     "TestSocketBudgetIncludesUnhandshakenConnections"),
    ("one identity cannot occupy every request", "resources.go", "./spikes/a0-02-channel",
     "peer.active >= limits.MaxActivePerNode", "false", "TestNodeAdmissionCannotOccupyAllRequestSlots"),
    ("per-node request rate applies", "resources.go", "./spikes/a0-02-channel",
     "peer.requests.tokens < 1", "false", "TestRequestRateIsPerVerifiedNodeAndRefills"),
    ("global active count applies", "resources.go", "./spikes/a0-02-channel",
     "gate.active >= limits.MaxActive", "false", "TestGlobalAdmissionAndReadReservationsReturnOnCancel"),
    ("global read reservations apply", "resources.go", "./spikes/a0-02-channel",
     "cost > limits.MaxReadReservations-gate.reserved", "false", "TestGlobalAdmissionAndReadReservationsReturnOnCancel"),
    ("peer metadata has a hard cap", "resources.go", "./spikes/a0-02-channel",
     "if len(gate.peers) >= limits.MaxPeers {\n\t\t\treturn nil, 503\n\t\t}",
     "if false && len(gate.peers) >= limits.MaxPeers {\n\t\t\treturn nil, 503\n\t\t}",
     "TestAdmissionPeerTableIsBoundedAndEvictsOnlyIdle"),
    ("frame flood does not refresh health", "resources.go", "./spikes/a0-02-channel",
     "if peer.frames.tokens < 1 {", "if false && peer.frames.tokens < 1 {", "TestFrameRateCannotRefreshHealthAfterQuota"),
    ("per-node queued bytes apply", "panel.go", "./spikes/a0-02-channel",
     "cost > p.cfg.Limits.MaxQueueBytesPerNode-q.bytes", "false", "TestQueuedByteBudgetRejectsBeforeSequenceAndReleases"),
    ("global queued bytes apply", "panel.go", "./spikes/a0-02-channel",
     "cost > p.cfg.Limits.MaxQueueBytes-p.queuedBytes", "false", "TestGlobalQueuedBudgetIsSharedAndNotCreditedTwice"),
    ("ACK sequence binds final result", "panel.go", "./spikes/a0-02-channel",
     "if env.Ack.Seq != q.pending[idx].Command.Seq {", "if false && env.Ack.Seq != q.pending[idx].Command.Seq {",
     "TestNonfinalOrWrongSequenceAckCannotReleaseQueueBudget"),
    ("accepted is not a capacity credit", "panel.go", "./spikes/a0-02-channel",
     "if env.Ack.State == StateAccepted {\n\t\tp.states",
     "if env.Ack.State == StateAccepted {\n p.queuedBytes -= q.costs[env.Ack.CommandID]\n\t\tp.states",
     "TestNonfinalOrWrongSequenceAckCannotReleaseQueueBudget"),
    ("retry respects admission cooldown", "client.go", "./spikes/a0-02-channel",
     "if errors.As(err, &busy) {", "if false && errors.As(err, &busy) {", "TestRunHonorsRetryAfterWithoutRequestStorm"),
    ("old idle peer is not given a heartbeat deadline", "panel.go", "./spikes/a0-02-channel",
     "if contract.heartbeatReceipts {", "if true {", "TestLegacyWithoutReceiptsKeepsIdleStream"),
    ("silent current peer has a frame deadline", "panel.go", "./spikes/a0-02-channel",
     "time.Now().Add(p.cfg.Limits.FrameReadTimeout)", "time.Time{}", "TestQuietCurrentStreamHasFrameDeadline"),
    ("active limiter identity cannot be evicted", "resources.go", "./spikes/a0-02-channel",
     "old.active == 0 && now.Sub(old.used) >= time.Minute", "now.Sub(old.used) >= time.Minute",
     "TestActivePeerCannotBeEvictedForAnotherIdentity"),
    ("public enrollment has a separate quota", "resources.go", "./spikes/a0-02-channel",
     "if gate.enroll.tokens < 1 || gate.enrolling >= limits.MaxEnrollActive {",
     "if false && (gate.enroll.tokens < 1 || gate.enrolling >= limits.MaxEnrollActive) {",
     "TestEnrollmentStormCannotConsumeAuthenticatedBudget"),
    ("global request rate spans identities", "resources.go", "./spikes/a0-02-channel",
     "if gate.global.tokens < 1 {", "if false && gate.global.tokens < 1 {", "TestGlobalRequestRateAppliesAcrossIdentities"),
    ("slow writer cannot retain its slot", "panel.go", "./spikes/a0-02-channel",
     "writeDeadline(r, time.Now().Add(p.cfg.Limits.WriteTimeout))", "writeDeadline(r, time.Time{})",
     "TestSlowResponseConsumerReturnsStreamSlot"),
]


def run(directory, package, pattern):
    return subprocess.run([GO, "test", "-trimpath", package, "-run", "^" + pattern + "$", "-count=1", "-timeout=20s"],
                          cwd=directory, capture_output=True, text=True, timeout=120)


def main():
    for name, filename, _, original, _, _ in CASES:
        source = (ROOT / "spikes/a0-02-channel" / filename).read_text()
        if source.count(original) != 1:
            raise SystemExit("mutation anchor is not unique: " + name)
    print(f"Verified mutation anchors: {len(CASES)}", flush=True)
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
