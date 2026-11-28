"""Disposable Linux loopback experiment; never used by the production agent.

Requires the owner's test VPS and passwordless sudo for a temporary systemd
unit / exact fixture sockets. Does not change firewall, SSH or routing tables.
Generated configurations contain disposable secrets and stay in a private dir.
"""

import argparse
import hashlib
import http.server
import json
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

from session_tools import Origin, summarize

MARKS = {"alice": 0x4D490101, "bob": 0x4D490102}
ORIGIN_PORT = 18182
API_PORT = 10187
SERVER_PORT = 24545
SOCKS = {"alice": 10905, "bob": 10906}


def socket_filter(mark, port=ORIGIN_PORT):
    if type(mark) is not int or mark not in MARKS.values() or port != ORIGIN_PORT:
        raise ValueError("only exact fixture marks and origin port are allowed")
    return ["src", "127.0.0.1", "and", "dst", "127.0.0.1", "and", "dport", "=",
            str(port), "and", "fwmark", "=", hex(mark)]


def owned_sockets(output, pid):
    lines = output.strip().splitlines()
    return bool(lines) and all(set(re.findall(r"pid=(\d+)", line)) == {str(pid)}
                               and '"xray"' in line for line in lines)


def udp_socket_filter(output, pid, mark):
    socket_filter(mark)  # validates the fixture mark, never accepts zero/masks.
    lines = output.strip().splitlines()
    if len(lines) != 1 or not owned_sockets(output, pid):
        raise ValueError("one UDP socket owned by the fixture is required")
    columns = lines[0].split()
    local = re.fullmatch(r"127\.0\.0\.1:(\d+)", columns[3]) if len(columns) >= 5 else None
    if (columns[0] != "UNCONN" or local is None or not 1 <= int(local[1]) <= 65535
            or columns[4] not in ("0.0.0.0:*", "0.0.0.0:0")
            or "fwmark:" + hex(mark) not in columns):
        raise ValueError("UDP socket must be a marked unconnected loopback fixture")
    return ["src", "127.0.0.1", "and", "sport", "=", local[1], "and", "dst", "0.0.0.0",
            "and", "dport", "=", "0", "and", "fwmark", "=", hex(mark)]


def inbound_ports(output, pid, previous=()):
    ports = []
    for line in output.strip().splitlines():
        columns = line.split()
        if len(columns) < 5 or not owned_sockets(line, pid) or columns[4] != f"127.0.0.1:{SERVER_PORT}":
            continue
        local = re.fullmatch(r"127\.0\.0\.1:(\d+)", columns[3])
        if local and int(local[1]) not in previous:
            ports.append(int(local[1]))
    return ports


def run(*args, timeout=15):
    return subprocess.run([str(arg) for arg in args], capture_output=True, text=True,
                          check=True, timeout=timeout).stdout


def wait_for(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.025)
    return False


class Fixture:
    def __init__(self, xray, directory, mode):
        self.xray, self.directory, self.mode = xray, directory, mode
        self.unit = "mimas-selective-" + uuid.uuid4().hex[:12]
        self.children, self.files = [], []
        self.client_pids = {}
        self.server_pid = None
        self.unit_started = False

    def config(self):
        keys = run(self.xray, "x25519")
        private = re.search(r"(?im)^PrivateKey:\s*(\S+)", keys)
        public = re.search(r"(?im)^(?:Password(?: \(PublicKey\))?|PublicKey):\s*(\S+)", keys)
        if not private or not public:
            raise RuntimeError("cannot parse disposable REALITY keys")
        users = {name: str(uuid.uuid4()) for name in SOCKS}
        flow = "xtls-rprx-vision" if self.mode in ("vision", "udp") else ""
        stream = {"network": "tcp", "security": "reality", "realitySettings": {
            "target": "www.microsoft.com:443", "serverNames": ["www.microsoft.com"],
            "privateKey": private[1], "shortIds": ["1234567890abcdef"]}}
        allow_origin = {"finalRules": [{"action": "allow", "ip": ["127.0.0.1/32"],
                                        "port": str(ORIGIN_PORT), "network": "tcp,udp"}]}
        server = {"log": {"loglevel": "warning", "access": "none"},
                  "api": {"tag": "api", "listen": f"127.0.0.1:{API_PORT}",
                          "services": ["HandlerService", "RoutingService"]},
                  "inbounds": [{"tag": "vless-test", "listen": "127.0.0.1", "port": SERVER_PORT,
                                "protocol": "vless", "settings": {"decryption": "none", "clients": [
                                    {"id": value, "email": name, "flow": flow} for name, value in users.items()]},
                                "streamSettings": stream}],
                  "outbounds": [{"tag": "user-" + name, "protocol": "freedom", "settings": allow_origin,
                                 "sendThrough": "127.0.0.1",
                                 "streamSettings": {"sockopt": {"mark": MARKS[name]}}} for name in SOCKS],
                  "routing": {"rules": [{"type": "field", "user": [name], "outboundTag": "user-" + name}
                                        for name in SOCKS]}}
        self.write("server.json", server)
        self.write("revoked-routing.json", {"routing": {"rules": [
            {"type": "field", "ruleTag": "revoke-alice", "user": ["alice"], "outboundTag": "blocked"},
            *server["routing"]["rules"]]}})
        server["outbounds"].append({"tag": "blocked", "protocol": "blackhole"})
        self.write("server.json", server)
        for name in SOCKS:
            client = {"log": {"loglevel": "warning", "access": "none"},
                      "inbounds": [{"listen": "127.0.0.1", "port": SOCKS[name], "protocol": "socks",
                                    "settings": {"udp": True}}],
                      "outbounds": [{"protocol": "vless", "settings": {"vnext": [
                          {"address": "127.0.0.1", "port": SERVER_PORT,
                           "users": [{"id": users[name], "flow": flow, "encryption": "none"}]}]},
                          "mux": {"enabled": self.mode == "mux", "concurrency": 8},
                          "streamSettings": {"network": "tcp", "security": "reality", "realitySettings": {
                              "fingerprint": "chrome", "serverName": "www.microsoft.com",
                              "publicKey": public[1], "shortId": "1234567890abcdef"}}}]}
            self.write("client-" + name + ".json", client)
        run(self.xray, "run", "-test", "-c", self.directory / "server.json")

    def write(self, name, content):
        (self.directory / name).write_text(json.dumps(content))

    def child(self, args, label):
        log = (self.directory / (label + ".log")).open("wb")
        self.files.append(log)
        process = subprocess.Popen([str(arg) for arg in args], stdout=log, stderr=log,
                                   env={**os.environ, "NO_PROXY": "", "no_proxy": ""})
        self.children.append(process)
        return process

    def start(self):
        self.config()
        run("sudo", "-n", "systemd-run", "--quiet", "--unit=" + self.unit,
            "--property=User=" + os.environ["USER"], "--property=AmbientCapabilities=CAP_NET_ADMIN",
            "--property=CapabilityBoundingSet=CAP_NET_ADMIN", "--property=NoNewPrivileges=yes",
            "--property=RuntimeMaxSec=180", self.xray, "run", "-c", self.directory / "server.json")
        self.unit_started = True
        self.server_pid = int(run("systemctl", "show", self.unit, "--property=MainPID", "--value").strip())
        if self.server_pid <= 1:
            raise RuntimeError("test Xray did not start")
        for name in SOCKS:
            self.client_pids[name] = self.child([self.xray, "run", "-c", self.directory / ("client-" + name + ".json")], name).pid
        for name in SOCKS:
            if not wait_for(lambda: self.probe(name), timeout=15):
                raise RuntimeError("fixture client did not connect: " + name)

    def curl_args(self, name, path):
        return ["curl", "--noproxy", "", "-s", "--max-time", "30", "--socks5-hostname",
                f"127.0.0.1:{SOCKS[name]}", f"http://127.0.0.1:{ORIGIN_PORT}/{path}"]

    def probe(self, name):
        result = subprocess.run(self.curl_args(name, "small") + ["-o", "/dev/null", "-w", "%{http_code}",
                                                                 "--max-time", "1"],
                                capture_output=True, text=True, timeout=3)
        return result.returncode == 0 and result.stdout == "200"

    def selected(self, name):
        return run("sudo", "-n", "ss", "-Hntpe", "-4", *socket_filter(MARKS[name]))

    def execute(self, action):
        self.start()
        before_downloads = run("sudo", "-n", "ss", "-Hntp", "-4", "dst", "127.0.0.1", "dport", "=", str(SERVER_PORT))
        previous_alice_ports = inbound_ports(before_downloads, self.client_pids["alice"])
        downloads = {}
        sizes = lambda: {name: (self.directory / (name + ".bin")).stat().st_size for name in SOCKS}
        for name in SOCKS:
            downloads[name] = self.child(self.curl_args(name, "stream") + ["-o", self.directory / (name + ".bin")],
                                         "download-" + name)
        if not wait_for(lambda: all((self.directory / (name + ".bin")).exists() for name in SOCKS)):
            raise RuntimeError("no download output")
        before = sizes()
        time.sleep(0.3)
        if not all(sizes()[name] > before[name] for name in SOCKS):
            raise RuntimeError("both downloads must grow before the action")
        for name in SOCKS:
            if not owned_sockets(self.selected(name), self.server_pid):
                raise RuntimeError("marked socket ownership precondition failed: " + name)
        before_transports = run("sudo", "-n", "ss", "-Hntp", "-4", "dst", "127.0.0.1", "dport", "=", str(SERVER_PORT))
        # Mux reuses its existing transport; plain/Vision downloads create a new
        # transport. Exclude the earlier readiness probes from their attribution.
        alice_ports = inbound_ports(before_transports, self.client_pids["alice"],
                                    previous=previous_alice_ports if self.mode == "vision" else ())
        if not alice_ports:
            raise RuntimeError("cannot attribute Alice's server transport")
        started = time.monotonic()
        run(self.xray, "api", "rmu", f"--server=127.0.0.1:{API_PORT}", "-tag=vless-test", "alice")
        if action == "socket-kill-block":
            run(self.xray, "api", "adrules", f"--server=127.0.0.1:{API_PORT}", self.directory / "revoked-routing.json")
        if action in ("socket-kill", "socket-kill-block"):
            # Recheck after revocation. Never kill a selector with unknown owners.
            if not owned_sockets(self.selected("alice"), self.server_pid):
                raise RuntimeError("socket ownership changed; kill refused")
            run("sudo", "-n", "ss", "-K", "-Hnt", "-4", *socket_filter(MARKS["alice"]))
        elif action == "remove-outbound":
            run(self.xray, "api", "rmo", f"--server=127.0.0.1:{API_PORT}", "user-alice")
        closed = wait_for(lambda: downloads["alice"].poll() is not None, timeout=10)
        elapsed = int((time.monotonic() - started) * 1000)
        before = sizes()
        time.sleep(0.5)
        after = sizes()
        server_states = []
        for port in alice_ports:
            output = run("sudo", "-n", "ss", "-Hntp", "-4", "src", "127.0.0.1", "sport", "=", str(SERVER_PORT),
                         "and", "dst", "127.0.0.1", "dport", "=", str(port))
            server_states.extend(line.split()[0] for line in output.strip().splitlines() if owned_sockets(line, self.server_pid))
        result = {"mode": self.mode, "action": action, "alice_download_exited": closed,
                  "observed_exit_ms": elapsed if closed else None,
                  "alice_payload_still_grows": after["alice"] > before["alice"],
                  "bob_payload_grows": after["bob"] > before["bob"],
                  "bob_download_running": downloads["bob"].poll() is None,
                  "alice_server_transports_before": len(alice_ports),
                  "alice_server_transport_states_after": server_states,
                  "alice_new_allowed": self.probe("alice"), "bob_new_allowed": self.probe("bob"),
                  "same_server_pid": int(run("systemctl", "show", self.unit, "--property=MainPID", "--value")) == self.server_pid,
                  "alice_marked_sockets_after_probe": len(self.selected("alice").strip().splitlines()),
                  "bob_marked_sockets_after_probe": len(self.selected("bob").strip().splitlines())}
        return result

    def execute_udp(self, action):
        self.start()
        associations = {}
        try:
            for name in SOCKS:
                control = socket.create_connection(("127.0.0.1", SOCKS[name]), timeout=3)
                control.sendall(b"\x05\x01\x00")
                if control.recv(2) != b"\x05\x00":
                    raise RuntimeError("SOCKS handshake failed")
                control.sendall(b"\x05\x03\x00\x01" + b"\x00" * 6)
                response = control.recv(10)
                if len(response) != 10 or response[:4] != b"\x05\x00\x00\x01":
                    raise RuntimeError("fixture requires IPv4 SOCKS UDP associate")
                address = socket.inet_ntoa(response[4:8])
                relay = ("127.0.0.1" if address == "0.0.0.0" else address, int.from_bytes(response[8:10], "big"))
                if relay[0] != "127.0.0.1":
                    raise RuntimeError("SOCKS relay must be loopback")
                datagram = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                datagram.bind(("127.0.0.1", 0))
                datagram.settimeout(0.4)
                associations[name] = control, datagram, relay

            def echo(name):
                _, datagram, relay = associations[name]
                payload = uuid.uuid4().bytes
                frame = b"\x00\x00\x00\x01\x7f\x00\x00\x01" + ORIGIN_PORT.to_bytes(2, "big") + payload
                datagram.sendto(frame, relay)
                try:
                    return datagram.recv(4096).endswith(payload)
                except socket.timeout:
                    return False

            def selected(name):
                return run("sudo", "-n", "ss", "-Hnuape", "-4", "fwmark", "=", hex(MARKS[name]))

            for name in SOCKS:
                if not wait_for(lambda: echo(name), timeout=8):
                    raise RuntimeError("UDP origin did not echo through " + name)
                if not owned_sockets(selected(name), self.server_pid):
                    diagnostic = run("sudo", "-n", "ss", "-Hnuape", "fwmark", "=", hex(MARKS[name]))
                    diagnostic = re.sub(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", "[address]", diagnostic)
                    raise RuntimeError("UDP destination selector did not find an owned socket: " + name + "; " + diagnostic)
            run(self.xray, "api", "rmu", f"--server=127.0.0.1:{API_PORT}", "-tag=vless-test", "alice")
            run(self.xray, "api", "adrules", f"--server=127.0.0.1:{API_PORT}", self.directory / "revoked-routing.json")
            exact = udp_socket_filter(selected("alice"), self.server_pid, MARKS["alice"])
            kill_result = None
            if action == "socket-kill-block":
                kill_result = subprocess.run(["sudo", "-n", "ss", "-K", "-Hnua", "-4", *exact],
                                             capture_output=True, text=True, timeout=5)
            return {"mode": "udp", "action": action, "kill_returncode": kill_result.returncode if kill_result else None,
                    "alice_echo_after": [echo("alice") for _ in range(5)],
                    "bob_echo_after": [echo("bob") for _ in range(5)],
                    "alice_marked_sockets_after": len(selected("alice").strip().splitlines())}
        finally:
            for control, datagram, _ in associations.values():
                control.close()
                datagram.close()

    def close(self):
        for child in self.children:
            if child.poll() is None:
                child.terminate()
        for child in self.children:
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        for stream in self.files:
            stream.close()
        if self.unit_started:
            run("sudo", "-n", "systemctl", "stop", self.unit)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--xray", type=Path, required=True)
    parser.add_argument("--xray-sha256", required=True)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--udp-repeat", type=int, default=3)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--only", choices=("all", "vision", "mux", "udp"), default="all")
    parser.add_argument("--candidate-only", action="store_true", help="omit negative controls for additional diagnostics")
    args = parser.parse_args()
    if not 1 <= args.repeat <= 100 or not 1 <= args.udp_repeat <= 100:
        parser.error("repeat and udp-repeat must be 1..100")
    if hashlib.sha256(args.xray.read_bytes()).hexdigest() != args.xray_sha256:
        parser.error("Xray binary digest does not match")
    version = run(args.xray, "version").splitlines()[0]
    if not version.startswith("Xray 26.10.31 "):
        parser.error("this fixture is pinned to Xray 26.10.31")
    for port in [ORIGIN_PORT, API_PORT, SERVER_PORT, *SOCKS.values()]:
        with socket.socket() as check:
            check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            check.bind(("127.0.0.1", port))
    for mark in MARKS.values():
        if run("sudo", "-n", "ss", "-Hnt", "-4", *socket_filter(mark)).strip():
            parser.error("fixture mark/destination already in use")
    os.umask(0o077)
    results = {"xray": version, "binary_sha256": args.xray_sha256, "loopback_only": True, "cases": []}
    class Echo(socketserver.BaseRequestHandler):
        def handle(self):
            payload, connection = self.request
            connection.sendto(payload, self.client_address)

    with http.server.ThreadingHTTPServer(("127.0.0.1", ORIGIN_PORT), Origin) as origin, \
            socketserver.ThreadingUDPServer(("127.0.0.1", ORIGIN_PORT), Echo) as udp_origin:
        threading.Thread(target=origin.serve_forever, daemon=True).start()
        threading.Thread(target=udp_origin.serve_forever, daemon=True).start()
        try:
            scenarios = [("vision", "rmu"), ("vision", "remove-outbound")]
            scenarios += [("vision", "socket-kill")]
            scenarios += [("vision", "socket-kill-block")] * args.repeat
            scenarios += [("mux", "socket-kill")]
            scenarios += [("mux", "socket-kill-block")]
            scenarios += [("udp", "route-block")]
            scenarios += [("udp", "socket-kill-block")] * args.udp_repeat
            if args.only != "all":
                scenarios = [(mode, action) for mode, action in scenarios if mode == args.only]
            if args.candidate_only:
                scenarios = [(mode, action) for mode, action in scenarios if action == "socket-kill-block"]
            for mode, action in scenarios:
                with tempfile.TemporaryDirectory(prefix="mimas-selective-") as directory:
                    fixture = Fixture(args.xray, Path(directory), mode)
                    try:
                        result = fixture.execute_udp(action) if mode == "udp" else fixture.execute(action)
                        results["cases"].append(result)
                        args.out.write_text(json.dumps(results, indent=2) + "\n")
                        print(json.dumps(result), flush=True)
                    finally:
                        fixture.close()
        finally:
            origin.shutdown()
            udp_origin.shutdown()
    measured = [case["observed_exit_ms"] for case in results["cases"]
                if case["mode"] == "vision" and case["action"] == "socket-kill-block"]
    success = all(case["alice_download_exited"] and not case["alice_new_allowed"]
                  and case["bob_payload_grows"] and case["bob_download_running"]
                  and case["bob_new_allowed"] and case["same_server_pid"] for case in results["cases"]
                  if case["mode"] == "vision" and case["action"] == "socket-kill-block") if measured else None
    results["vision_socket_kill_passed"] = success
    if success and measured:
        results["vision_observed_exit_ms"] = summarize(args.repeat, measured)
    args.out.write_text(json.dumps(results, indent=2) + "\n")
    if success is False:
        raise SystemExit("vision socket-kill criteria failed; inspect aggregate results")


if __name__ == "__main__":
    main()
