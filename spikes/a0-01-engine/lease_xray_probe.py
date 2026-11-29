"""AuthorizationLease enforcement against a real patched Xray (A0-01/06, MIM-NODE-006).

Strict mode: only the "panel" (this probe) installs leases; the Agent
(`mimas-journal enforce`, one process per run, SIGKILLed at random moments)
revokes every user whose lease expired: durable event + intent, rmu on the
patched build (active flows close), final reading. Clock faults are injected
only into the Agent processes through test environment variables: a wall
offset, a different boot id and an unsynchronized flag. The host clock, NTP,
network, firewall and SSH are never touched. Loopback only.
"""

import argparse
import hashlib
import http.server
import json
import math
import os
from pathlib import Path
import random
import socket
import subprocess
import tempfile
import threading
import time
import uuid

from journal_xray_probe import JournalFixture
from selective_probe import API_PORT, ORIGIN_PORT, SERVER_PORT, SOCKS, run, wait_for
from session_tools import Origin, summarize

UPSTREAM = "a4a3dff5b20c2faae567b742c172c7b95e75c083"
TAG = "vless-test"
PAUSE_MS = 40


class LeaseAgent:
    def __init__(self, binary, directory, xray, rng, ttl_ms):
        self.binary, self.xray, self.rng, self.ttl_ms = binary, xray, rng, ttl_ms
        self.state, self.panel = directory / "journal.json", directory / "panel.json"
        self.clock_env = {}
        self.kills = 0
        self.versions = {name: 0 for name in SOCKS}

    def call(self, command, *extra, kill_probability=0.0, check=True):
        arguments = [self.binary, command, "-state", self.state, "-panel", self.panel, "-xray", self.xray,
                     "-api", f"127.0.0.1:{API_PORT}", "-tag", TAG, *extra]
        env = {**os.environ, "MIMAS_JOURNAL_TEST_PAUSE_MS": str(PAUSE_MS), **self.clock_env}
        process = subprocess.Popen([str(a) for a in arguments], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, env=env)
        if kill_probability and self.rng.random() < kill_probability:
            time.sleep(self.rng.uniform(0, 0.15))
            if process.poll() is None:
                process.kill()
                process.communicate()
                self.kills += 1
                return None
        stdout, stderr = process.communicate(timeout=30)
        if process.returncode:
            if check:
                raise RuntimeError(f"journal {command} failed: {stderr.strip()}")
            return dict(error=stderr.strip())
        return json.loads(stdout)

    def show(self):
        return self.call("show")

    def install(self, name, ttl_ms=None, check=True):
        """The panel issues a lease: deadline = panel wall clock + TTL."""
        ttl_ms = ttl_ms or self.ttl_ms
        self.versions[name] += 1
        expires = int(time.time() * 1000) + ttl_ms
        return self.call("lease-install", "-user", name, "-version", str(self.versions[name]),
                         "-ttl-ms", str(ttl_ms), "-expires-unix-ms", str(expires), check=check)

    def enforce(self, instance, kill_probability=0.0):
        return self.call("enforce", "-instance", instance, kill_probability=kill_probability)

    def deliver(self):
        self.call("collect", "-instance", self.instance)
        self.call("deliver")


def percentiles(samples):
    return summarize(len(samples), [math.ceil(s) for s in samples]) if samples else None


def series(args, rng):
    with tempfile.TemporaryDirectory(prefix="mimas-lease-xray-") as directory:
        directory = Path(directory)
        fixture = JournalFixture(args.server, args.client, directory, "vision")
        agent = LeaseAgent(args.journal, directory, args.server, rng, args.ttl_ms)
        downloads = {name: [] for name in SOCKS}
        result = dict(checks={}, scenarios={}, engine_leases=args.engine_leases)
        saved_env = {k: os.environ.get(k) for k in ("MIMAS_LEASE_FILE", "MIMAS_JOURNAL_LEASE_FILE")}
        if args.engine_leases:
            # ADR-0010: the Agent keeps the lease file in step, the patched Xray enforces it.
            os.environ["MIMAS_LEASE_FILE"] = os.environ["MIMAS_JOURNAL_LEASE_FILE"] = str(directory / "engine-leases.json")

        def download(name):
            downloads[name].append(fixture.child(fixture.curl_args(name, "stream") + ["--max-time", "600", "-o", os.devnull],
                                                 f"download-{name}-{len(downloads[name])}"))

        def authorized():
            return set(agent.show()["authorized"] or [])

        def readd(name):
            """Panel back online: fresh lease → Authorize (requires the lease) → adu."""
            agent.install(name)
            agent.call("authorize-leased", "-user", name)
            path = directory / f"readd-{name}.json"
            if not path.exists():
                config = json.loads((directory / "server.json").read_text())
                inbound = config["inbounds"][0]
                inbound["settings"]["clients"] = [c for c in inbound["settings"]["clients"] if c["email"] == name]
                fixture.write(path.name, {"inbounds": [inbound]})
            run(fixture.xray, "api", "adu", f"--server=127.0.0.1:{API_PORT}", path)
            if not wait_for(lambda: fixture.probe(name), timeout=10):
                raise RuntimeError("re-authorized user cannot connect: " + name)
            download(name)

        def wait_revoked(name, deadline, renew=(), kill_probability=0.0, limit=None):
            """Run the Agent loop until name is revoked; renew others meanwhile."""
            last_renew, early = 0.0, False
            limit = limit or deadline + 15
            while time.monotonic() < limit:
                now = time.monotonic()
                if now - last_renew >= 1.0:
                    for other in renew:
                        agent.install(other)
                    last_renew = now
                agent.enforce(agent.instance, kill_probability=kill_probability)
                after = time.monotonic()
                if name not in authorized():
                    if after < deadline:
                        early = True
                    return after, early
                time.sleep(0.2)
            raise RuntimeError(f"{name} was not revoked after its lease expired")

        def closed_after(name, start):
            if not wait_for(lambda: all(p.poll() is not None for p in downloads[name]), timeout=10):
                return None
            return time.monotonic() - start

        try:
            agent.call("init", "-node", "node-a")
            agent.instance = uuid.uuid4().hex
            agent.call("start", "-instance", agent.instance, "-users", "alice,bob")
            for name in SOCKS:  # long enough to outlast Xray start-up when Xray enforces leases
                agent.install(name, ttl_ms=60000 if args.engine_leases else None)
            fixture.start()
            for name in SOCKS:
                download(name)

            # A. Offline expiry of alice while bob is renewed; Agent killed at random.
            revoke_ms, closed_ms = [], []
            ok = dict(no_early_revoke=True, new_connection_refused=True, bob_unaffected=True, flows_closed=True)
            for cycle in range(args.cycles):
                if cycle:
                    readd("alice")
                before = time.monotonic()
                agent.install("alice")
                deadline = before + args.ttl_ms / 1000  # conservative: lease received after `before`
                bob_before = fixture.oracle()["bob_downlink"]
                revoked, early = wait_revoked("alice", deadline, renew=("bob",), kill_probability=0.25)
                ok["no_early_revoke"] &= not early
                revoke_ms.append(max(0.0, (revoked - deadline) * 1000))  # early revokes fail no_early_revoke
                closed = closed_after("alice", deadline)
                ok["flows_closed"] &= closed is not None
                if closed is not None:
                    closed_ms.append(closed * 1000)
                ok["new_connection_refused"] &= not fixture.probe("alice")
                ok["bob_unaffected"] &= ("bob" in authorized() and all(p.poll() is None for p in downloads["bob"])
                                         and fixture.oracle()["bob_downlink"] > bob_before)
                if cycle % 4 == 3:
                    agent.deliver()
            result["scenarios"]["offline_expiry"] = dict(
                cycles=args.cycles, revoke_after_deadline_ms=percentiles(revoke_ms),
                flows_closed_after_deadline_ms=percentiles(closed_ms), agent_kills=agent.kills, **ok)
            result["checks"].update({"A_" + k: v for k, v in ok.items()})

            # B. Wall clock 1 h back: renewals refused as skew, boot clock still expires both.
            readd("alice")
            before = time.monotonic()
            for name in SOCKS:
                agent.install(name)
            agent.clock_env = {"MIMAS_JOURNAL_TEST_WALL_OFFSET_MS": "-3600000"}
            refused = agent.install("bob", check=False)
            deadline = before + args.ttl_ms / 1000
            revoked_alice, early_alice = wait_revoked("alice", deadline)
            revoked_bob, early_bob = wait_revoked("bob", deadline)
            result["checks"]["B_backward_wall_renewal_refused"] = "error" in refused and "skew" in refused["error"]
            result["checks"]["B_backward_wall_no_extension"] = not early_alice and not early_bob and \
                revoked_bob - deadline < 2.0
            result["scenarios"]["wall_backward"] = dict(renewal=refused, revoke_after_deadline_ms=[
                round((revoked_alice - deadline) * 1000), round((revoked_bob - deadline) * 1000)])
            agent.clock_env = {}

            # C. Wall clock 1 h forward: access narrows immediately, renewal refused as expired.
            for name in SOCKS:
                readd(name)
            for name in SOCKS:
                agent.install(name, ttl_ms=60000)
            agent.clock_env = {"MIMAS_JOURNAL_TEST_WALL_OFFSET_MS": "3600000"}
            start = time.monotonic()
            refused = agent.install("bob", check=False)
            agent.enforce(agent.instance)
            narrowed = authorized()
            result["checks"]["C_forward_wall_narrows_now"] = not narrowed & set(SOCKS) and time.monotonic() - start < 5
            result["checks"]["C_forward_wall_renewal_refused"] = "error" in refused and "expired" in refused["error"]
            result["scenarios"]["wall_forward"] = dict(renewal=refused, seconds_to_revoke=round(time.monotonic() - start, 3))
            agent.clock_env = {}

            # D/E inject another boot id into the Agent only. With engine leases the
            # real Xray keeps the real boot id, so the reboot cases are covered by
            # unit tests (journal rebinding, engine boot-id check) instead.
            if args.engine_leases:
                result["scenarios"]["reboot_synced"] = result["scenarios"]["reboot_unsynced"] = "unit tests only"
            # D. Simulated reboot (new boot id), synchronized wall: wall-only, bob renewed.
            for name in (() if args.engine_leases else SOCKS):
                readd(name)
            if not args.engine_leases:
                before = time.monotonic()
                agent.install("alice")
                agent.clock_env = {"MIMAS_JOURNAL_TEST_BOOT_ID": "simulated-reboot-" + uuid.uuid4().hex}
                deadline = before + args.ttl_ms / 1000
                revoked, early = wait_revoked("alice", deadline, renew=("bob",))
                result["checks"]["D_reboot_synced_wall_only"] = not early and "bob" in authorized()
                result["scenarios"]["reboot_synced"] = dict(revoke_after_deadline_ms=round((revoked - deadline) * 1000))
                agent.clock_env = {}
                self_check_e = True
            else:
                self_check_e = False

            # E. Simulated reboot without a synchronized clock: everything expires.
            if self_check_e:
                readd("alice")
                for name in SOCKS:
                    agent.install(name, ttl_ms=60000)
                agent.clock_env = {"MIMAS_JOURNAL_TEST_BOOT_ID": "simulated-reboot-" + uuid.uuid4().hex,
                                   "MIMAS_JOURNAL_TEST_WALL_UNSYNCED": "1"}
                refused = agent.install("bob", check=False)
                agent.enforce(agent.instance)
                result["checks"]["E_reboot_unsynced_expires_all"] = not authorized() & set(SOCKS)
                result["checks"]["E_unsynced_renewal_refused"] = "error" in refused and "clock not trusted" in refused["error"]
                result["scenarios"]["reboot_unsynced"] = dict(renewal=refused)
                agent.clock_env = {}

            # F. Engine restart after expiry: only servable users are materialized.
            if self_check_e or "bob" not in authorized():
                readd("bob")
            # F checks materialization, not expiry: bob's lease must outlast the Xray
            # restart (the first engine-lease run used the 3 s TTL here; the engine
            # then correctly refused bob's expired lease, see LEASE-REPORT.md).
            agent.install("bob", ttl_ms=args.restart_ttl_ms)
            agent.deliver()
            servable = agent.call("servable")["users"] or []
            fixture.server.kill()
            fixture.server.wait()
            instance2 = uuid.uuid4().hex
            agent.call("start", "-instance", instance2, "-users", ",".join(servable))
            agent.instance = instance2
            config = fixture.materialize(servable, "server-instance2.json")
            fixture.server = fixture.child([fixture.xray, "run", "-c", config], "server-instance2")
            fixture.server_pid = fixture.server.pid
            bob_back = wait_for(lambda: fixture.probe("bob"), timeout=20)
            alice_refused = not fixture.probe("alice")
            result["scenarios"]["restart"] = dict(servable=servable, bob_back=bob_back, alice_refused=alice_refused)
            result["checks"]["F_restart_materializes_only_servable"] = servable == ["bob"] and bob_back and alice_refused

            show = agent.show()
            expiries = args.cycles + (4 if args.engine_leases else 7)  # A: cycles; B: 2; C: 2; D: 1; E: 2
            events = [e for e in show.get("events") or [] if e["kind"] == "lease-expired"]
            result["lease_expired_events"] = len(events)
            result["event_reasons"] = sorted({e["reason"] for e in events})
            result["checks"]["one_durable_event_per_expiry"] = len(events) == expiries
            result["agent_kills"] = agent.kills
            result["passed"] = all(result["checks"].values())
            return result
        finally:
            fixture.close()
            for key, value in saved_env.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", type=Path, required=True)
    parser.add_argument("--server-sha256", required=True)
    parser.add_argument("--client", type=Path, required=True)
    parser.add_argument("--client-sha256", required=True)
    parser.add_argument("--journal", type=Path, required=True)
    parser.add_argument("--source-commit", required=True)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--cycles", type=int, default=20)
    parser.add_argument("--ttl-ms", type=int, default=3000)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--restart-ttl-ms", type=int, default=60000, help="bob's lease before the F restart")
    parser.add_argument("--engine-leases", action="store_true",
                        help="ADR-0010: the patched Xray enforces the Agent's lease file")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.repeat <= 10 or not 2 <= args.cycles <= 50 or not 2000 <= args.ttl_ms <= 60000:
        parser.error("repeat 1..10, cycles 2..50, ttl-ms 2000..60000")
    for field in ("server", "client"):
        binary = getattr(args, field).resolve()
        setattr(args, field, binary)
        if hashlib.sha256(binary.read_bytes()).hexdigest() != getattr(args, field + "_sha256"):
            parser.error("binary digest mismatch: " + field)
        if not run(binary, "version").startswith("Xray 26.10.31 "):
            parser.error("fixture requires Xray 26.10.31")
    args.journal = args.journal.resolve()
    os.umask(0o077)
    for port in [ORIGIN_PORT, API_PORT, SERVER_PORT, *SOCKS.values()]:
        with socket.socket() as check:
            check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            check.bind(("127.0.0.1", port))
    rng = random.Random(args.seed)
    result = dict(source_commit=args.source_commit, upstream_commit=UPSTREAM, server_sha256=args.server_sha256,
                  client_sha256=args.client_sha256, journal_sha256=hashlib.sha256(args.journal.read_bytes()).hexdigest(),
                  loopback_only=True, ttl_ms=args.ttl_ms, cycles=args.cycles, repeat=args.repeat, seed=args.seed,
                  host_clock_modified=False, engine_leases=args.engine_leases,
                  restart_ttl_ms=args.restart_ttl_ms, series=[])
    try:
        with http.server.ThreadingHTTPServer(("127.0.0.1", ORIGIN_PORT), Origin) as origin:
            threading.Thread(target=origin.serve_forever, daemon=True).start()
            try:
                for _ in range(args.repeat):
                    item = series(args, rng)
                    result["series"].append(item)
                    args.out.write_text(json.dumps(result, indent=2) + "\n")
                    print(json.dumps(item), flush=True)
            finally:
                origin.shutdown()
    except Exception as error:
        result["aborted_error_type"] = type(error).__name__
        result["aborted_error"] = str(error)[:400]
        result["success"] = False
        args.out.write_text(json.dumps(result, indent=2) + "\n")
        raise SystemExit("lease series aborted; partial output is not success") from None
    result["success"] = len(result["series"]) == args.repeat and all(s["passed"] for s in result["series"])
    args.out.write_text(json.dumps(result, indent=2) + "\n")
    if not result["success"]:
        raise SystemExit("lease criteria failed; every attempted series retained")


if __name__ == "__main__":
    main()
