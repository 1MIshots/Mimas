"""Does an AuthorizationLease keep its force while the Agent is absent? (MIM-NODE-006)

Unlike the random SIGKILLs of single Agent runs, here the Agent is gone for a
long interval: no `mimas-journal` process runs at all while the patched Xray
keeps serving. alice's lease expires inside that interval, bob's does not.
The probe observes Xray directly (counters, active downloads, new connection
attempts) after the deadline, then lets the Agent return and records how late
the revoke happens. The guarantee holds only if alice gets no new connection
and no new bytes after deadline + grace while the Agent is absent.
Loopback only; host clock, network, firewall and SSH are not modified.
"""

import argparse
import hashlib
import http.server
import json
import os
from pathlib import Path
import random
import socket
import tempfile
import threading
import time
import uuid

from journal_xray_probe import JournalFixture
from lease_xray_probe import LeaseAgent, UPSTREAM
from selective_probe import API_PORT, ORIGIN_PORT, SERVER_PORT, SOCKS, run, wait_for
from session_tools import Origin


def trial(args, rng):
    with tempfile.TemporaryDirectory(prefix="mimas-lease-absence-") as directory:
        directory = Path(directory)
        fixture = JournalFixture(args.server, args.client, directory, "vision")
        agent = LeaseAgent(args.journal, directory, args.server, rng, args.ttl_ms)
        downloads = {name: [] for name in SOCKS}
        try:
            agent.call("init", "-node", "node-a")
            agent.instance = uuid.uuid4().hex
            agent.call("start", "-instance", agent.instance, "-users", "alice,bob")
            # Leases are issued once traffic flows, so the short TTL cannot end
            # during Xray start-up; the users are already authorized in Xray.
            fixture.start()
            for name in SOCKS:
                downloads[name].append(fixture.child(fixture.curl_args(name, "stream")
                                                     + ["--max-time", "600", "-o", os.devnull], "download-" + name))
            if not wait_for(lambda: fixture.oracle()["alice_downlink"] > 0, timeout=10):
                raise RuntimeError("alice download did not start")
            agent.install("bob", ttl_ms=args.absence_ms + 60000)
            before = time.monotonic()
            agent.install("alice")
            deadline = before + args.ttl_ms / 1000
            agent.enforce(agent.instance)  # last Agent run: nothing has expired yet
            last_agent_run = time.monotonic()
            if "alice" not in set(agent.show()["authorized"] or []):
                raise RuntimeError("alice revoked before her lease ended")
            # Agent absent from here: no mimas-journal process at all.
            grace = args.grace_ms / 1000
            while time.monotonic() < deadline + grace:
                time.sleep(0.05)
            at_grace = fixture.oracle()
            samples = []
            absence_end = last_agent_run + args.absence_ms / 1000
            while time.monotonic() < absence_end:
                time.sleep(1.0)
                samples.append(dict(after_deadline_s=round(time.monotonic() - deadline, 2),
                                    alice_new_connection=fixture.probe("alice"),
                                    alice_downloads_running=sum(p.poll() is None for p in downloads["alice"]),
                                    alice_downlink=fixture.oracle()["alice_downlink"]))
            end_absence = fixture.oracle()
            # Agent returns.
            returned = time.monotonic()
            agent.enforce(agent.instance)
            revoked = "alice" not in set(agent.show()["authorized"] or [])
            closed = wait_for(lambda: all(p.poll() is not None for p in downloads["alice"]), timeout=10)
            refused_after_return = not fixture.probe("alice")
            bytes_after = end_absence["alice_downlink"] - at_grace["alice_downlink"]
            new_connections = sum(s["alice_new_connection"] for s in samples)
            result = dict(
                ttl_ms=args.ttl_ms, grace_ms=args.grace_ms, agent_absent_ms=round((returned - last_agent_run) * 1000),
                agent_absent_after_deadline_ms=round((returned - deadline) * 1000),
                alice_bytes_after_deadline_plus_grace=bytes_after,
                alice_new_connections_accepted_after_deadline=new_connections, samples=samples,
                revoked_when_agent_returned=revoked, flows_closed_after_return=closed,
                refused_after_return=refused_after_return,
                bob_unaffected=fixture.oracle()["bob_downlink"] > at_grace["bob_downlink"])
            result["guarantee_held"] = bytes_after == 0 and new_connections == 0
            return result
        finally:
            fixture.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", type=Path, required=True)
    parser.add_argument("--server-sha256", required=True)
    parser.add_argument("--client", type=Path, required=True)
    parser.add_argument("--client-sha256", required=True)
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument("--source-commit", required=True)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--ttl-ms", type=int, default=4000)
    parser.add_argument("--absence-ms", type=int, default=20000)
    parser.add_argument("--grace-ms", type=int, default=1000)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.repeat <= 10 or not args.ttl_ms + 5000 <= args.absence_ms <= 600000:
        parser.error("repeat 1..10; absence must exceed TTL by at least 5 s")
    for field in ("server", "client"):
        binary = getattr(args, field).resolve()
        setattr(args, field, binary)
        if hashlib.sha256(binary.read_bytes()).hexdigest() != getattr(args, field + "_sha256"):
            parser.error("binary digest mismatch: " + field)
    args.journal = args.journal.resolve()
    os.umask(0o077)
    for port in [ORIGIN_PORT, API_PORT, SERVER_PORT, *SOCKS.values()]:
        with socket.socket() as check:
            check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            check.bind(("127.0.0.1", port))
    rng = random.Random(args.seed)
    result = dict(source_commit=args.source_commit, upstream_commit=UPSTREAM, server_sha256=args.server_sha256,
                  client_sha256=args.client_sha256, journal_sha256=hashlib.sha256(args.journal.read_bytes()).hexdigest(),
                  loopback_only=True, host_clock_modified=False, repeat=args.repeat, trials=[])
    try:
        with http.server.ThreadingHTTPServer(("127.0.0.1", ORIGIN_PORT), Origin) as origin:
            threading.Thread(target=origin.serve_forever, daemon=True).start()
            try:
                for _ in range(args.repeat):
                    item = trial(args, rng)
                    result["trials"].append(item)
                    args.out.write_text(json.dumps(result, indent=2) + "\n")
                    print(json.dumps({k: v for k, v in item.items() if k != "samples"}), flush=True)
            finally:
                origin.shutdown()
    except Exception as error:
        result["aborted_error_type"] = type(error).__name__
        result["aborted_error"] = str(error)[:400]
        result["measurement_complete"] = False
        args.out.write_text(json.dumps(result, indent=2) + "\n")
        raise SystemExit("absence measurement aborted; partial output") from None
    result["measurement_complete"] = len(result["trials"]) == args.repeat
    result["guarantee_held_in_all_trials"] = all(t["guarantee_held"] for t in result["trials"])
    args.out.write_text(json.dumps(result, indent=2) + "\n")
    if not result["guarantee_held_in_all_trials"]:
        raise SystemExit("lease did not keep its force while the Agent was absent; all trials retained")


if __name__ == "__main__":
    main()
