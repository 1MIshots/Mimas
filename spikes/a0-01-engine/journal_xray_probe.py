"""Accounting journal against a real patched Xray on loopback (A0-01/06).

The Agent is the `mimas-journal` CLI: one process per operation, so the probe
can SIGKILL it at random moments of collect/deliver/start/finalize. The engine
is the pinned patched Xray with per-user stats; clients are the stock build.
Long downloads run through Vision/REALITY while the probe revokes, re-adds the
same email and kills the Xray server itself. Truth at the end: the panel's
cumulative counters of the current instance must equal Xray's own counters
exactly. Loopback only; no firewall, SSH, routes or systemd changes.
"""

import argparse
import hashlib
import http.server
import json
import os
from pathlib import Path
import random
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import uuid

from accounting_probe import AccountingOrigin
from counter_tools import parse_stats
from internal_probe import InternalFixture
from readv_cost_tools import with_user_stats
from selective_probe import API_PORT, ORIGIN_PORT, SERVER_PORT, SOCKS, run, wait_for
from session_tools import Origin

UPSTREAM = "a4a3dff5b20c2faae567b742c172c7b95e75c083"
PAUSE_MS = 40  # test-only pause after each durable write of the journal CLI


def last_cumulative(records):
    """Last cumulative counters per (epoch, user) from the panel ledger."""
    result = {}
    for record in sorted(records, key=lambda b: b["seq"]):
        result[(record["counter_epoch"], record["user"])] = (record["cum_up"], record["cum_down"])
    return result


class JournalFixture(InternalFixture):
    def __init__(self, *args, origin_tls=False):
        super().__init__(*args)
        self.origin_tls = origin_tls

    def config(self):
        super().config()
        config = with_user_stats(json.loads((self.directory / "server.json").read_text()), True)
        if self.origin_tls:
            config["log"]["loglevel"] = "debug"  # copy-path markers; private temporary directory only
        self.write("server.json", config)
        run(self.xray, "run", "-test", "-c", self.directory / "server.json")

    def materialize(self, users, name):
        # Access State → runtime config: only currently authorized users.
        config = json.loads((self.directory / "server.json").read_text())
        inbound = config["inbounds"][0]
        inbound["settings"]["clients"] = [c for c in inbound["settings"]["clients"] if c["email"] in users]
        self.write(name, config)
        run(self.xray, "run", "-test", "-c", self.directory / name)
        return self.directory / name

    def curl_args(self, name, path):
        arguments = super().curl_args(name, path)
        if self.origin_tls:
            arguments[-1] = arguments[-1].replace("http://", "https://", 1)
            # Only the disposable loopback origin uses a self-signed test certificate.
            arguments += ["--insecure", "--tlsv1.3", "--tls-max", "1.3"]
        return arguments

    def markers(self, log):
        text = (self.directory / log).read_text(errors="replace")
        return dict(counted=text.count("CopyRawConn counted readv"), splice=text.count("CopyRawConn splice"))

    def oracle(self):
        return parse_stats(json.loads(run(self.xray, "api", "statsquery", f"--server=127.0.0.1:{API_PORT}",
                                          "-pattern=user>>>")))


class Agent:
    def __init__(self, binary, directory, xray, rng):
        self.binary, self.xray, self.rng = binary, xray, rng
        self.state, self.panel = directory / "journal.json", directory / "panel.json"
        self.kills = dict(collect=0, deliver=0, start=0, finalize=0, other=0)
        self.kills_after_save = 0
        self.dropped_acks = 0
        self.ops = 0
        self.durations = {}

    def call(self, command, *extra, kill_probability=0.0):
        arguments = [self.binary, command, "-state", self.state, "-panel", self.panel,
                     "-xray", self.xray, "-api", f"127.0.0.1:{API_PORT}", *extra]
        before = self.durable_view() if kill_probability and self.state.exists() else None
        started = time.monotonic()
        process = subprocess.Popen([str(a) for a in arguments], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                   env={**os.environ, "MIMAS_JOURNAL_TEST_PAUSE_MS": str(PAUSE_MS)})
        self.ops += 1
        if kill_probability and self.rng.random() < kill_probability:
            # Uniform over the observed duration of this operation, so kills
            # land both before and after its durable save.
            observed = sorted(self.durations.get(command, [0.03]))
            time.sleep(self.rng.uniform(0, observed[len(observed) // 2]))
            if process.poll() is None:
                process.kill()
                process.communicate()
                self.kills[command if command in self.kills else "other"] += 1
                if before is not None and self.durable_view() != before:
                    self.kills_after_save += 1
                return None
        stdout, stderr = process.communicate(timeout=30)
        self.durations.setdefault(command, []).append(time.monotonic() - started)
        if process.returncode:
            raise RuntimeError(f"journal {command} failed: {stderr.strip()}")
        return json.loads(stdout)

    def durable_view(self):
        view = self.show()
        # Go encodes empty slices as null.
        return view["next_seq"], len(view.get("panel_records") or []), len(view["pending"] or []),             view["instance"], tuple(view["revoking"] or []), tuple(view["authorized"] or [])

    def show(self):
        out = subprocess.run([str(self.binary), "show", "-state", str(self.state), "-panel", str(self.panel)],
                             capture_output=True, text=True, timeout=30)
        if out.returncode:
            raise RuntimeError("journal state unreadable: " + out.stderr.strip())
        return json.loads(out.stdout)

    def until(self, command, done, *extra):
        for _ in range(50):
            self.call(command, *extra, kill_probability=0.5)
            if done(self.show()):
                return
        raise RuntimeError(command + " never became durable")

    def round(self, instance):
        self.call("collect", "-instance", instance, kill_probability=0.35)
        drop = self.rng.random() < 0.25
        if self.call("deliver", *(["-drop-ack"] if drop else []), kill_probability=0.35) is not None and drop:
            self.dropped_acks += 1

    def quiesce(self, instance):
        self.call("collect", "-instance", instance)
        for _ in range(100):
            self.call("deliver")
            if not self.show()["pending"]:
                return
        raise RuntimeError("pending batches never drained")


def series(args, rng):
    with tempfile.TemporaryDirectory(prefix="mimas-journal-xray-") as directory:
        directory = Path(directory)
        fixture = JournalFixture(args.server, args.client, directory, "vision", origin_tls=args.origin_tls)
        agent = Agent(args.journal, directory, args.server, rng)
        downloads = {name: [] for name in SOCKS}
        result = dict(checks={})

        def download(name, count=2):
            for i in range(count):
                label = f"download-{name}-{len(downloads[name])}"
                downloads[name].append(fixture.child(fixture.curl_args(name, "stream")
                                                     + ["--max-time", "600", "-o", os.devnull], label))

        try:
            agent.call("init", "-node", "node-a")
            instance1 = uuid.uuid4().hex
            agent.until("start", lambda s: s["instance"] == instance1, "-instance", instance1, "-users", "alice,bob")
            fixture.start()
            download("alice")
            download("bob")
            for _ in range(args.rounds):
                time.sleep(0.25)
                agent.round(instance1)

            # Revoke: persisted intent → rmu on the patched build → final reading.
            agent.until("begin-revoke", lambda s: "alice" in s["revoking"], "-user", "alice")
            fixture.revoke()
            result["checks"]["alice_flows_closed"] = wait_for(
                lambda: all(p.poll() is not None for p in downloads["alice"]), timeout=10)
            agent.until("finalize", lambda s: "alice" not in s["revoking"], "-instance", instance1, "-user", "alice")
            agent.quiesce(instance1)
            show = agent.show()
            final = [b for b in show["panel_records"] if b["kind"] == "final" and b["user"] == "alice"]
            first, later = fixture.oracle(), None
            time.sleep(0.5)
            later = fixture.oracle()
            result["checks"]["final_equals_engine_after_rmu"] = (
                len(final) == 1 and (final[0]["cum_up"], final[0]["cum_down"]) ==
                (first["alice_uplink"], first["alice_downlink"]) == (later["alice_uplink"], later["alice_downlink"]))
            result["checks"]["bob_still_counting"] = later["bob_downlink"] > first["bob_downlink"]

            # Re-add the same email: same instance and epoch, counter continues.
            agent.until("authorize", lambda s: "alice" in s["authorized"], "-user", "alice")
            run(fixture.xray, "api", "adu", f"--server=127.0.0.1:{API_PORT}", directory / "readd-alice.json")
            if not wait_for(lambda: fixture.probe("alice"), timeout=10):
                raise RuntimeError("re-added alice cannot connect")
            download("alice")
            for _ in range(args.rounds):
                time.sleep(0.25)
                agent.round(instance1)

            # Engine crash: oracle snapshot (not seen by the Agent), then SIGKILL.
            agent.quiesce(instance1)
            durable = agent.show()["last_seen"]
            time.sleep(0.5)
            snapshot = fixture.oracle()
            fixture.server.kill()
            fixture.server.wait()
            result["unknown_tail_lower_bound_bytes"] = {
                name: snapshot[name + "_downlink"] - durable.get(name, {}).get("down", 0) for name in SOCKS}
            instance2 = uuid.uuid4().hex
            users = agent.show()["authorized"] or []
            agent.until("start", lambda s: s["instance"] == instance2, "-instance", instance2, "-users", ",".join(users))
            config = fixture.materialize(users, "server-instance2.json")
            fixture.server = fixture.child([fixture.xray, "run", "-c", config], "server-instance2")
            fixture.server_pid = fixture.server.pid
            for name in SOCKS:
                if not wait_for(lambda: fixture.probe(name), timeout=20):
                    raise RuntimeError("client did not reconnect to the new instance: " + name)
                download(name)
            for _ in range(args.rounds):
                time.sleep(0.25)
                agent.round(instance2)

            # Quiesce: stop traffic, let counters settle, drain the queue.
            for process in downloads["alice"] + downloads["bob"]:
                if process.poll() is None:
                    process.kill()
            # Quiescent = engine counters unchanged over 1 s, not a fixed delay:
            # Xray may still account bytes of closing flows after curl exits.
            samples = [fixture.oracle()]
            for _ in range(40):
                time.sleep(0.5)
                samples.append(fixture.oracle())
                if len(samples) >= 3 and samples[-1] == samples[-2] == samples[-3]:
                    break
            else:
                raise RuntimeError("engine counters did not settle after traffic stopped")
            result["settle_seconds"] = round(0.5 * (len(samples) - 1), 1)
            agent.quiesce(instance2)
            truth = fixture.oracle()
            show = agent.show()
            cumulative = last_cumulative(show["panel_records"])
            epochs = sorted({b["counter_epoch"] for b in show["panel_records"]})
            result["checks"]["two_epochs"] = epochs == [1, 2]
            result["current_instance_panel_vs_engine"] = {
                name: dict(panel=cumulative.get((2, name)), engine=(truth[name + "_uplink"], truth[name + "_downlink"]))
                for name in SOCKS}
            result["checks"]["current_instance_exact"] = all(
                cumulative.get((2, name)) == (truth[name + "_uplink"], truth[name + "_downlink"]) for name in SOCKS)
            first_new = {}
            for b in sorted(show["panel_records"], key=lambda b: b["seq"]):
                if b["counter_epoch"] == 2 and b["kind"] == "usage":
                    first_new.setdefault(b["user"], b)
            result["checks"]["new_instance_counts_from_zero"] = all(
                b["cum_up"] == b["up"] and b["cum_down"] == b["down"] for b in first_new.values()) and len(first_new) == 2
            lost = {b["user"] for b in show["panel_records"] if b["kind"] == "lost" and b["counter_epoch"] == 1}
            result["checks"]["killed_instance_users_lost_and_uncertain"] = (
                lost == set(SOCKS) and all(show["panel_uncertain"].get(name) for name in SOCKS))
            result["checks"]["readd_kept_epoch"] = all(
                b["counter_epoch"] == 1 for b in show["panel_records"] if b["instance"] == instance1)
            result["checks"]["server_survived_agent_kills"] = fixture.server.poll() is None
            if args.origin_tls:
                # HTTPS inside Vision: user stats must take counted readv, never splice.
                result["copy_markers"] = {log: fixture.markers(log) for log in ("server.log", "server-instance2.log")}
                result["checks"]["vision_counted_readv_both_instances"] = all(
                    m["counted"] > 0 and m["splice"] == 0 for m in result["copy_markers"].values())
            result["median_op_seconds"] = {k: round(sorted(v)[len(v) // 2], 4) for k, v in agent.durations.items()}
            result.update(agent_ops=agent.ops, agent_kills=agent.kills, kills_after_durable_save=agent.kills_after_save,
                          acks_dropped=agent.dropped_acks, panel_records=len(show["panel_records"]),
                          final_truth_bytes={k: truth[k] for k in sorted(truth)})
            result["passed"] = all(result["checks"].values())
            return result
        finally:
            fixture.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", type=Path, required=True)
    parser.add_argument("--server-sha256", required=True)
    parser.add_argument("--client", type=Path, required=True)
    parser.add_argument("--client-sha256", required=True)
    parser.add_argument("--journal", type=Path, required=True, help="built mimas-journal binary")
    parser.add_argument("--source-commit", required=True)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--rounds", type=int, default=12)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--origin-tls", action="store_true", help="HTTPS/TLS 1.3 origin inside Vision; require counted readv")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.repeat <= 20 or not 4 <= args.rounds <= 60:
        parser.error("repeat must be 1..20 and rounds 4..60")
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
                  client_sha256=args.client_sha256,
                  journal_sha256=hashlib.sha256(args.journal.read_bytes()).hexdigest(),
                  loopback_only=True, origin_tls13=args.origin_tls, seed=args.seed, rounds_per_phase=args.rounds, repeat=args.repeat, series=[])
    try:
        with tempfile.TemporaryDirectory(prefix="mimas-journal-cert-") as certificates,                 http.server.ThreadingHTTPServer(("127.0.0.1", ORIGIN_PORT),
                                                AccountingOrigin if args.origin_tls else Origin) as origin:
            if args.origin_tls:
                key, cert = Path(certificates) / "origin.key", Path(certificates) / "origin.pem"
                run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost",
                    "-days", "1", "-keyout", key, "-out", cert)
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_3
                context.load_cert_chain(cert, key)
                origin.socket = context.wrap_socket(origin.socket, server_side=True)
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
        result["aborted_error"] = str(error)[:300] if "journal" in str(error) else None
        result["success"] = False
        args.out.write_text(json.dumps(result, indent=2) + "\n")
        raise SystemExit("journal series aborted; partial output is not success") from None
    result["success"] = len(result["series"]) == args.repeat and all(s["passed"] for s in result["series"])
    args.out.write_text(json.dumps(result, indent=2) + "\n")
    if not result["success"]:
        raise SystemExit("journal criteria failed; every attempted series retained")


if __name__ == "__main__":
    main()
