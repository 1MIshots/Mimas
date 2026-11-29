"""Loopback-only stock-client test of the experimental server-side Xray patch."""

import argparse
import hashlib
import http.server
import json
import math
import os
from pathlib import Path
import re
import socket
import socketserver
import subprocess
import tempfile
import threading
import time
import uuid

from selective_probe import API_PORT, ORIGIN_PORT, SERVER_PORT, SOCKS, Fixture, run, wait_for
from session_tools import Origin, summarize


def shared_outbound(server):
    server = json.loads(json.dumps(server))
    settings = next(outbound["settings"] for outbound in server["outbounds"] if outbound["protocol"] == "freedom")
    server["outbounds"] = [{"tag": "direct", "protocol": "freedom", "settings": settings, "sendThrough": "127.0.0.1"}]
    server["routing"] = {"rules": []}
    server["api"]["services"] = ["HandlerService"]
    return server


def owned_lines(output, pid):
    return [line for line in output.strip().splitlines()
            if set(re.findall(r"pid=(\d+)", line)) == {str(pid)}]


def transport_filter(port):
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("fixture requires an exact unprivileged client source port")
    return ["src", "127.0.0.1", "sport", "=", str(port), "and", "dst", "127.0.0.1", "dport", "=", str(SERVER_PORT)]


def read_exact(connection, count):
    data = b""
    while len(data) < count:
        part = connection.recv(count - len(data))
        if not part:
            raise RuntimeError("SOCKS handshake ended early")
        data += part
    return data


class Association:
    def __init__(self, name):
        self.name = name
        self.control = socket.create_connection(("127.0.0.1", SOCKS[name]), timeout=3)
        self.control.sendall(b"\x05\x01\x00")
        if read_exact(self.control, 2) != b"\x05\x00":
            raise RuntimeError("SOCKS authentication negotiation failed")
        self.control.sendall(b"\x05\x03\x00\x01" + b"\x00" * 6)
        reply = read_exact(self.control, 10)
        if reply[:4] != b"\x05\x00\x00\x01":
            raise RuntimeError("fixture requires IPv4 UDP association")
        address = socket.inet_ntoa(reply[4:8])
        if address not in ("0.0.0.0", "127.0.0.1"):
            raise RuntimeError("SOCKS relay escaped loopback")
        self.relay = ("127.0.0.1", int.from_bytes(reply[8:10], "big"))
        self.datagram = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.datagram.bind(("127.0.0.1", 0))

    def echo(self):
        payload = self.name.encode() + b":" + uuid.uuid4().bytes
        frame = b"\x00\x00\x00\x01\x7f\x00\x00\x01" + ORIGIN_PORT.to_bytes(2, "big") + payload
        self.datagram.sendto(frame, self.relay)
        deadline = time.monotonic() + 0.5
        while time.monotonic() < deadline:
            self.datagram.settimeout(max(0.001, deadline - time.monotonic()))
            try:
                if self.datagram.recv(4096).endswith(payload):
                    return True
            except socket.timeout:
                return False
        return False

    def close(self):
        self.control.close()
        self.datagram.close()


class EchoOrigin(socketserver.BaseRequestHandler):
    def handle(self):
        payload, connection = self.request
        name = payload.split(b":", 1)[0].decode("ascii", errors="ignore")
        if name not in SOCKS:
            return
        with self.server.ledger_lock:
            self.server.ledger[name] = self.client_address[1]
        connection.sendto(payload, self.client_address)


class InternalFixture(Fixture):
    def __init__(self, server, client, directory, mode):
        super().__init__(server, directory, mode)
        self.stock_client = client

    def config(self):
        super().config()
        server = shared_outbound(json.loads((self.directory / "server.json").read_text()))
        self.write("server.json", server)
        original = json.loads(json.dumps(server["inbounds"][0]))
        original["settings"]["clients"] = [u for u in original["settings"]["clients"] if u["email"] == "alice"]
        self.write("readd-alice.json", {"inbounds": [original]})
        if self.mode == "udp":
            for name in SOCKS:
                path = self.directory / ("client-" + name + ".json")
                client = json.loads(path.read_text())
                # XUDP enabled, TCP mux disabled: Vision TCP stays on its normal path.
                client["outbounds"][0]["mux"] = {"enabled": True, "concurrency": -1, "xudpConcurrency": 8}
                self.write(path.name, client)
        run(self.xray, "run", "-test", "-c", self.directory / "server.json")

    def start(self):
        self.config()
        self.server = self.child([self.xray, "run", "-c", self.directory / "server.json"], "server")
        self.server_pid = self.server.pid
        self.client_processes = {}
        for name in SOCKS:
            child = self.child([self.stock_client, "run", "-c", self.directory / ("client-" + name + ".json")], name)
            self.client_processes[name] = child
            self.client_pids[name] = child.pid
        for name in SOCKS:
            if not wait_for(lambda: self.probe(name), timeout=20):
                raise RuntimeError("stock client could not reach fixture origin: " + name)

    def transports(self, name):
        output = run("ss", "-Hntp", "-4", "dst", "127.0.0.1", "dport", "=", str(SERVER_PORT))
        ports = []
        for line in owned_lines(output, self.client_pids[name]):
            columns = line.split()
            local = re.fullmatch(r"127\.0\.0\.1:(\d+)", columns[3])
            if local and columns[0] == "ESTAB" and columns[4] == f"127.0.0.1:{SERVER_PORT}":
                ports.append(int(local[1]))
        return ports

    def server_states(self, ports):
        states = []
        for port in ports:
            output = run("ss", "-Hntp", "-4", "src", "127.0.0.1", "sport", "=", str(SERVER_PORT),
                         "and", "dst", "127.0.0.1", "dport", "=", str(port))
            states.extend(line.split()[0] for line in owned_lines(output, self.server_pid))
        return states

    def revoke(self):
        started = time.monotonic()
        run(self.xray, "api", "rmu", f"--server=127.0.0.1:{API_PORT}", "-timeout=5", "-tag=vless-test", "alice")
        return round((time.monotonic() - started) * 1000, 3), started

    def detach_client_transports(self, name):
        ports = self.transports(name)
        if not ports:
            raise RuntimeError("no owned transport to detach")
        for port in ports:
            if self.client_processes[name].poll() is not None:
                raise RuntimeError("stock client exited; interruption refused")
            exact = transport_filter(port)
            before = run("ss", "-Hntp", "-4", *exact)
            if not before.strip() or len(owned_lines(before, self.client_pids[name])) != len(before.strip().splitlines()):
                raise RuntimeError("exact transport is not owned by the fixture client")
            run("sudo", "-n", "ss", "-K", "-Hnt", "-4", *exact)
        return len(ports)

    def udp(self, origin, detach):
        self.start()
        associations = {}
        try:
            for name in SOCKS:
                associations[name] = Association(name)
                if not wait_for(associations[name].echo, timeout=12):
                    raise RuntimeError("UDP origin not reached: " + name)
            with origin.ledger_lock:
                before = dict(origin.ledger)
            detached_count = self.detach_client_transports("alice") if detach else 0
            if detach and not wait_for(associations["alice"].echo, timeout=12):
                raise RuntimeError("XUDP did not reattach after transport interruption")
            with origin.ledger_lock:
                after = dict(origin.ledger)
            preserved = before["alice"] == after["alice"]
            if detach and not preserved:
                raise RuntimeError("UDP worker was recreated, so detached-worker survival was not exercised")
            api_ms, _ = self.revoke()

            def socket_states(port):
                output = run("ss", "-Hnuap", "-4", "src", "127.0.0.1", "sport", "=", str(port))
                return [line.split()[0] for line in owned_lines(output, self.server_pid)]

            alice_at_ack, bob_at_ack = socket_states(after["alice"]), socket_states(after["bob"])
            alice_echoes = [associations["alice"].echo() for _ in range(5)]
            bob_echoes = [associations["bob"].echo() for _ in range(5)]
            result = dict(mode="udp", api_ms=api_ms, detached_transports=detached_count,
                          detached_udp_worker_preserved=preserved, alice_udp_socket_states_at_ack=alice_at_ack,
                          bob_udp_socket_states_at_ack=bob_at_ack, alice_echo_after=alice_echoes,
                          bob_echo_after=bob_echoes, same_server_pid=self.server.poll() is None)
            result["passed"] = not alice_at_ack and bool(bob_at_ack) and not any(alice_echoes) and all(bob_echoes) and result["same_server_pid"]
            return result
        finally:
            for association in associations.values():
                association.close()

    def tcp(self, flows):
        self.start()
        previous = self.transports("alice")
        downloads = {name: [] for name in SOCKS}
        paths = {name: [] for name in SOCKS}
        for name in SOCKS:
            for i in range(flows):
                path = self.directory / f"{name}-{i}.bin"
                paths[name].append(path)
                downloads[name].append(self.child(self.curl_args(name, "stream") + ["-o", path], f"download-{name}-{i}"))

        def sizes(name):
            return [path.stat().st_size if path.exists() else 0 for path in paths[name]]

        if not wait_for(lambda: all(all(sizes(name)) for name in SOCKS), timeout=10):
            raise RuntimeError("not all parallel downloads started")
        before = {name: sizes(name) for name in SOCKS}
        time.sleep(0.3)
        if not all(all(after > old for after, old in zip(sizes(name), before[name])) for name in SOCKS):
            raise RuntimeError("both users' parallel downloads must grow before revoke")
        ports = self.transports("alice")
        if self.mode == "vision":
            ports = [port for port in ports if port not in previous]
        if not ports or (self.mode == "vision" and len(ports) != flows):
            raise RuntimeError("cannot attribute all original Alice transports")
        api_ms, started = self.revoke()
        states_at_ack = self.server_states(ports)
        closed = wait_for(lambda: all(p.poll() is not None for p in downloads["alice"]),
                          timeout=max(0, 10 - (time.monotonic() - started)))
        exit_ms = round((time.monotonic() - started) * 1000, 3) if closed else None
        before = {name: sizes(name) for name in SOCKS}
        time.sleep(0.5)
        stable_alice = sizes("alice") == before["alice"]
        bob_grows = all(after > old for after, old in zip(sizes("bob"), before["bob"]))
        fresh_alice, fresh_bob = self.probe("alice"), self.probe("bob")
        run(self.xray, "api", "adu", f"--server=127.0.0.1:{API_PORT}", self.directory / "readd-alice.json")
        readded = wait_for(lambda: self.probe("alice"), timeout=10)
        old_still_closed = all(p.poll() is not None for p in downloads["alice"])
        result = dict(mode=self.mode, flows_per_user=flows, api_ms=api_ms, observed_exit_ms=exit_ms,
                      alice_all_exited=closed, alice_payload_stopped=stable_alice,
                      alice_server_states_at_ack=states_at_ack, alice_original_transports=len(ports),
                      alice_new_allowed=fresh_alice, bob_new_allowed=fresh_bob, bob_all_payloads_grow=bob_grows,
                      bob_all_running=all(p.poll() is None for p in downloads["bob"]),
                      same_server_pid=self.server.poll() is None, readded_alice_allowed=readded,
                      old_downloads_stayed_closed=old_still_closed)
        result["passed"] = (closed and stable_alice and not states_at_ack and not fresh_alice and fresh_bob
                            and bob_grows and result["bob_all_running"] and result["same_server_pid"]
                            and readded and old_still_closed)
        return result

    def close(self):
        # All processes are ordinary children owned by this fixture; no systemd,
        # network administration capability, firewall or host route changes.
        super().close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", type=Path, required=True)
    parser.add_argument("--client", type=Path, required=True)
    parser.add_argument("--server-sha256", required=True)
    parser.add_argument("--client-sha256", required=True)
    parser.add_argument("--source-commit", required=True)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--flows", type=int, default=3)
    parser.add_argument("--udp-repeat", type=int, default=1)
    parser.add_argument("--detach", action="store_true", help="inject a verified interruption of only Alice's test transport before UDP revoke")
    parser.add_argument("--only", choices=("all", "vision", "mux", "udp"), default="all")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.repeat <= 50 or not 1 <= args.flows <= 8 or not 1 <= args.udp_repeat <= 50:
        parser.error("repeat and udp-repeat must be 1..50, flows must be 1..8")
    args.server, args.client = args.server.resolve(), args.client.resolve()
    for binary, digest in [(args.server, args.server_sha256), (args.client, args.client_sha256)]:
        if hashlib.sha256(binary.read_bytes()).hexdigest() != digest:
            parser.error("binary digest does not match")
        if not run(binary, "version").startswith("Xray 26.10.31 "):
            parser.error("fixture is pinned to Xray 26.10.31")
    os.umask(0o077)
    for port in [ORIGIN_PORT, API_PORT, SERVER_PORT, *SOCKS.values()]:
        with socket.socket() as check:
            check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            check.bind(("127.0.0.1", port))
    result = dict(source_commit=args.source_commit, upstream_commit="a4a3dff5b20c2faae567b742c172c7b95e75c083",
                  server_sha256=args.server_sha256, client_sha256=args.client_sha256,
                  loopback_only=True, shared_freedom_outbound=True, revocation_uses_os_socket_kill=False,
                  detachment_injection_uses_os_socket_kill=args.detach, cases=[])
    with http.server.ThreadingHTTPServer(("127.0.0.1", ORIGIN_PORT), Origin) as origin, \
            socketserver.ThreadingUDPServer(("127.0.0.1", ORIGIN_PORT), EchoOrigin) as udp_origin:
        udp_origin.ledger, udp_origin.ledger_lock = {}, threading.Lock()
        threading.Thread(target=origin.serve_forever, daemon=True).start()
        threading.Thread(target=udp_origin.serve_forever, daemon=True).start()
        try:
            modes = ("vision", "mux", "udp") if args.only == "all" else (args.only,)
            for mode in modes:
                for _ in range(args.udp_repeat if mode == "udp" else args.repeat):
                    with tempfile.TemporaryDirectory(prefix="mimas-internal-") as directory:
                        fixture = InternalFixture(args.server, args.client, Path(directory), mode)
                        try:
                            case = fixture.udp(udp_origin, args.detach) if mode == "udp" else fixture.tcp(args.flows)
                            result["cases"].append(case)
                            args.out.write_text(json.dumps(result, indent=2) + "\n")
                            print(json.dumps(case), flush=True)
                        finally:
                            fixture.close()
        finally:
            origin.shutdown()
            udp_origin.shutdown()
    result["success"] = all(case["passed"] for case in result["cases"])
    if result["success"]:
        result["latency_ms_rounded_up_nearest_rank"] = {}
        for mode in ("vision", "mux"):
            cases = [case for case in result["cases"] if case["mode"] == mode]
            if cases:
                result["latency_ms_rounded_up_nearest_rank"][mode] = {
                    "api": summarize(args.repeat, [math.ceil(case["api_ms"]) for case in cases]),
                    "client_exit": summarize(args.repeat, [math.ceil(case["observed_exit_ms"]) for case in cases]),
                }
    args.out.write_text(json.dumps(result, indent=2) + "\n")
    if not result["success"]:
        raise SystemExit("internal revocation criteria failed; every attempted case retained")


if __name__ == "__main__":
    main()
