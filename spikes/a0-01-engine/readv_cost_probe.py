"""Loopback-only cost of the counted readv path versus Linux splice (A0-01/06).

Three variants per repetition, rotated: the patched build with per-user stats
(counted readv), the same binary without user stats (splice) and the same-
toolchain stock build with stats (upstream splice, counter after the flow).
One Vision/REALITY TCP flow per transfer through a disposable TLS 1.3 origin.
Server CPU is utime+stime of the whole server process from /proc. Client,
origin and server share one host, so throughput is a comparison under the same
contention, not a capacity claim. Never run on production infrastructure.
"""

import argparse
import hashlib
import http.server
import json
import os
from pathlib import Path
import platform
import re
import socket
import ssl
import subprocess
import tempfile
import threading
import time

from counter_tools import parse_stats
from internal_probe import InternalFixture
from readv_cost_tools import (MIB, VARIANTS, copy_path_ok, counters_cover, process_cpu_ticks, summarize,
                              trial_metrics, trial_order, with_user_stats)
from selective_probe import API_PORT, ORIGIN_PORT, SERVER_PORT, SOCKS, run, wait_for

UPSTREAM = "a4a3dff5b20c2faae567b742c172c7b95e75c083"
BLOCK = b"\x00" * MIB
MARKERS = {"counted": "CopyRawConn counted readv", "splice": "CopyRawConn splice"}


class CostOrigin(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/small":
            length = 16384
        else:
            match = re.fullmatch(r"/bulk/([1-9][0-9]{0,11})", self.path)
            if not match:
                self.send_error(404)
                return
            length = int(match[1])
        self.send_response(200)
        self.send_header("Content-Length", str(length))
        self.end_headers()
        try:
            view = memoryview(BLOCK)
            remaining = length
            while remaining:
                part = min(remaining, len(BLOCK))
                self.wfile.write(view[:part])
                remaining -= part
        except (BrokenPipeError, ConnectionResetError, ssl.SSLError):
            pass

    def do_PUT(self):
        if self.path != "/upload" or not (self.headers.get("Content-Length") or "").isdigit():
            self.send_error(400)
            return
        remaining = int(self.headers["Content-Length"])
        received = 0
        while remaining:
            data = self.rfile.read(min(remaining, len(BLOCK)))
            if not data:
                break
            received += len(data)
            remaining -= len(data)
        with self.server.upload_lock:
            self.server.uploads.append(received)
        body = str(received).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class CostFixture(InternalFixture):
    def __init__(self, server, client, directory, user_stats):
        super().__init__(server, client, directory, "vision")
        self.user_stats = user_stats

    def config(self):
        super().config()
        config = with_user_stats(json.loads((self.directory / "server.json").read_text()), self.user_stats)
        config["log"]["loglevel"] = "debug"  # Copy-path markers; kept in the private temporary directory.
        self.write("server.json", config)
        run(self.xray, "run", "-test", "-c", self.directory / "server.json")

    def curl_args(self, name, path):
        # Only the disposable loopback origin uses a self-signed test certificate.
        return ["curl", "--noproxy", "", "-s", "--max-time", "30", "--socks5-hostname",
                f"127.0.0.1:{SOCKS[name]}", f"https://127.0.0.1:{ORIGIN_PORT}/{path}",
                "--insecure", "--tlsv1.3", "--tls-max", "1.3"]

    def markers(self):
        text = (self.directory / "server.log").read_text(errors="replace")
        return {path: text.count(marker) for path, marker in MARKERS.items()}

    def cpu_ticks(self, pid):
        return process_cpu_ticks(Path(f"/proc/{pid}/stat").read_text())

    def alice_counters(self):
        if not self.user_stats:
            return None
        return parse_stats(json.loads(run(self.xray, "api", "statsquery", f"--server=127.0.0.1:{API_PORT}",
                                          "-pattern=user>>>")))

    def transfer(self, direction, size, origin):
        counter_key = "alice_downlink" if direction == "download" else "alice_uplink"
        arguments = self.curl_args("alice", "bulk/" + str(size) if direction == "download" else "upload")
        arguments[arguments.index("30")] = "600"
        if direction == "upload":
            source = self.directory / "upload.sparse"
            with source.open("wb") as handle:
                handle.truncate(size)  # Sparse: no disk blocks, reads as zeros under inner TLS.
            arguments += ["-T", source, "-H", "Expect:"]
            with origin.upload_lock:
                origin.uploads.clear()
        arguments += ["-o", os.devnull, "-w", "%{size_download} %{size_upload} %{http_code}"]
        markers_before = self.markers()
        counters_before = self.alice_counters()
        server_before = self.cpu_ticks(self.server_pid)
        client_before = self.cpu_ticks(self.client_pids["alice"])
        started = time.monotonic()
        completed = subprocess.run([str(a) for a in arguments], capture_output=True, text=True, timeout=660)
        wall = time.monotonic() - started
        server_after = self.cpu_ticks(self.server_pid)
        client_after = self.cpu_ticks(self.client_pids["alice"])
        fields = completed.stdout.split()
        if completed.returncode or len(fields) != 3 or fields[2] != "200":
            raise RuntimeError("bulk transfer failed")
        if direction == "download":
            moved = int(fields[0])
        else:
            with origin.upload_lock:
                received = list(origin.uploads)
            moved = received[0] if len(received) == 1 and int(fields[1]) == size else -1
        delta = None

        def settled():
            nonlocal delta
            after = self.alice_counters()
            delta = None if after is None else after[counter_key] - counters_before[counter_key]
            return counters_cover(self.user_stats, size, delta)

        # Stock splice reports the user counter only after the flow returns.
        counted_in_time = wait_for(settled, timeout=3)
        markers_after = self.markers()
        counted = markers_after["counted"] - markers_before["counted"]
        spliced = markers_after["splice"] - markers_before["splice"]
        clk_tck = os.sysconf("SC_CLK_TCK")
        metrics = trial_metrics(expected_bytes=size, moved_bytes=moved, wall_seconds=wall,
                                cpu_ticks=server_after - server_before, clk_tck=clk_tck)
        metrics["client_cpu_ms_per_gib_context"] = trial_metrics(
            expected_bytes=size, moved_bytes=moved, wall_seconds=wall,
            cpu_ticks=client_after - client_before, clk_tck=clk_tck)["server_cpu_ms_per_gib"]
        return dict(direction=direction, bytes=size, wall_seconds=round(wall, 3),
                    server_cpu_ticks=server_after - server_before, counted_markers=counted,
                    splice_markers=spliced, user_counter_delta=delta, counter_covers_payload=counted_in_time,
                    metrics=metrics, same_server_pid=self.server.poll() is None)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--patched", type=Path, required=True)
    parser.add_argument("--patched-sha256", required=True)
    parser.add_argument("--stock", type=Path, required=True)
    parser.add_argument("--stock-sha256", required=True)
    parser.add_argument("--source-commit", required=True)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--mib", type=int, default=512)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.repeat <= 30 or not 16 <= args.mib <= 4096:
        parser.error("repeat must be 1..30 and mib 16..4096")
    binaries = {}
    for field in ("patched", "stock"):
        binary = getattr(args, field).resolve()
        if hashlib.sha256(binary.read_bytes()).hexdigest() != getattr(args, field + "_sha256"):
            parser.error("binary digest mismatch: " + field)
        if not run(binary, "version").startswith("Xray 26.10.31 "):
            parser.error("cost fixture requires Xray 26.10.31")
        binaries[field] = binary
    servers = {"selective": binaries["patched"], "stock": binaries["stock"]}
    os.umask(0o077)
    for port in [ORIGIN_PORT, API_PORT, SERVER_PORT, *SOCKS.values()]:
        with socket.socket() as check:
            check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            check.bind(("127.0.0.1", port))
    cpu_model = next((line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
                      if line.startswith("model name")), "unknown")
    size = args.mib * MIB
    result = dict(source_commit=args.source_commit, upstream_commit=UPSTREAM,
                  patched_sha256=args.patched_sha256, stock_sha256=args.stock_sha256,
                  client_sha256=args.stock_sha256, loopback_only=True, origin_tls13=True, flows_per_transfer=1,
                  bytes_per_transfer=size, repeat=args.repeat, variants=VARIANTS,
                  host=dict(cpus=os.cpu_count(), kernel=platform.release(), cpu_model=cpu_model,
                            clk_tck=os.sysconf("SC_CLK_TCK")),
                  trials=[])
    try:
        with tempfile.TemporaryDirectory(prefix="mimas-readv-cert-") as certificates, \
                http.server.ThreadingHTTPServer(("127.0.0.1", ORIGIN_PORT), CostOrigin) as origin:
            origin.uploads, origin.upload_lock = [], threading.Lock()
            key, cert = Path(certificates) / "origin.key", Path(certificates) / "origin.pem"
            run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost",
                "-days", "1", "-keyout", key, "-out", cert)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = context.maximum_version = ssl.TLSVersion.TLSv1_3
            context.load_cert_chain(cert, key)
            origin.socket = context.wrap_socket(origin.socket, server_side=True)
            threading.Thread(target=origin.serve_forever, daemon=True).start()
            try:
                for repetition, name in trial_order(args.repeat):
                    variant = VARIANTS[name]
                    with tempfile.TemporaryDirectory(prefix="mimas-readv-") as directory:
                        fixture = CostFixture(servers[variant["server"]], binaries["stock"], Path(directory),
                                              variant["user_stats"])
                        try:
                            fixture.start()
                            for direction in ("download", "upload"):
                                item = fixture.transfer(direction, size, origin)
                                item.update(repetition=repetition, variant=name)
                                item["path_ok"] = copy_path_ok(variant["expected_path"], item["counted_markers"],
                                                               item["splice_markers"])
                                item["passed"] = (item["path_ok"] and item["counter_covers_payload"]
                                                  and item["same_server_pid"])
                                result["trials"].append(item)
                                args.out.write_text(json.dumps(result, indent=2) + "\n")
                                print(json.dumps(item), flush=True)
                        finally:
                            fixture.close()
            finally:
                origin.shutdown()
    except Exception as error:
        # Never serialize private config/key-bearing subprocess output.
        result["aborted_error_type"] = type(error).__name__
        result["success"] = False
        args.out.write_text(json.dumps(result, indent=2) + "\n")
        raise SystemExit("readv cost series aborted; partial output is not a measurement") from None
    try:
        result["summary"] = summarize(result["trials"], args.repeat)
        result["success"] = True
    except ValueError:
        result["success"] = False
    args.out.write_text(json.dumps(result, indent=2) + "\n")
    if not result["success"]:
        raise SystemExit("copy-path or counter evidence failed; every attempted trial retained")


if __name__ == "__main__":
    main()
