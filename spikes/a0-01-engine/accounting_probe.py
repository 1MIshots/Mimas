"""Loopback-only counters across rmu, reset and re-add on the pinned Xray build."""

import argparse
import hashlib
import http.server
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time

from counter_tools import alice_stable, parse_stats
from internal_probe import InternalFixture
from selective_probe import API_PORT, ORIGIN_PORT, SERVER_PORT, SOCKS, run
from session_tools import Origin


class AccountingFixture(InternalFixture):
    def __init__(self, *args, reset=False):
        super().__init__(*args)
        self.reset = reset
        self.accounting = {}

    def config(self):
        super().config()
        config = json.loads((self.directory / "server.json").read_text())
        config["api"]["services"].append("StatsService")
        config["stats"] = {}
        config["policy"] = {"levels": {"0": {"statsUserUplink": True, "statsUserDownlink": True}}}
        self.write("server.json", config)
        run(self.xray, "run", "-test", "-c", self.directory / "server.json")

    def stats(self, reset=False):
        arguments = [self.xray, "api", "statsquery", f"--server=127.0.0.1:{API_PORT}",
                     "-pattern=user>>>"]
        if reset:
            arguments.append("-reset")
        return parse_stats(json.loads(run(*arguments)))

    def revoke(self):
        # Read/reset only once before rmu; the first post-ACK read and subsequent
        # samples are non-destructive. No Alice traffic is started in this window.
        before = self.stats(reset=self.reset)
        api_ms, started = super().revoke()
        first = self.stats()
        samples = []
        sample_offsets = []
        for _ in range(5):
            time.sleep(0.2)
            samples.append(self.stats())
            sample_offsets.append(round((time.monotonic() - started) * 1000, 3))
        last = samples[-1]
        quiet = alice_stable(first, samples)
        bob_grew = last["bob_downlink"] > first["bob_downlink"]
        monotone = all(first[key] >= before[key] for key in ("alice_uplink", "alice_downlink"))
        self.accounting = dict(reset_before_revoke=self.reset, before=before, first_after_ack=first,
                               later_samples=samples, later_sample_offsets_from_rmu_ms=sample_offsets,
                               alice_stable=quiet, bob_counter_grew=bob_grew,
                               cumulative_did_not_drop=monotone if not self.reset else None)
        self.sealed = first
        if self.reset:
            drained = self.stats(reset=True)
            zero = self.stats()
            self.accounting.update(final_reset=drained, after_final_reset=zero,
                                   reset_drained_same_alice=all(drained[k] == first[k] for k in
                                                              ("alice_uplink", "alice_downlink")),
                                   alice_zero_after_final_reset=all(zero[k] == 0 for k in
                                                                   ("alice_uplink", "alice_downlink")))
            self.sealed = zero
        return api_ms, started

    def tcp(self, flows):
        result = super().tcp(flows)
        after_readd = self.stats()
        new_counted = all(after_readd[k] > self.sealed[k] for k in ("alice_uplink", "alice_downlink"))
        self.accounting.update(after_readd=after_readd, readded_traffic_counted=new_counted)
        result["accounting"] = self.accounting
        checks = [self.accounting["alice_stable"], self.accounting["bob_counter_grew"], new_counted]
        if self.reset:
            checks += [self.accounting["reset_drained_same_alice"], self.accounting["alice_zero_after_final_reset"]]
        else:
            checks.append(self.accounting["cumulative_did_not_drop"])
        result["passed"] = result["passed"] and all(checks)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server", type=Path, required=True)
    parser.add_argument("--client", type=Path, required=True)
    parser.add_argument("--server-sha256", required=True)
    parser.add_argument("--client-sha256", required=True)
    parser.add_argument("--source-commit", required=True)
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--flows", type=int, default=3)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.repeat <= 25 or not 1 <= args.flows <= 8:
        parser.error("repeat must be 1..25 and flows 1..8")
    for field, digest in (("server", args.server_sha256), ("client", args.client_sha256)):
        binary = getattr(args, field).resolve()
        setattr(args, field, binary)
        if hashlib.sha256(binary.read_bytes()).hexdigest() != digest:
            parser.error("binary digest mismatch")
        if not run(binary, "version").startswith("Xray 26.10.31 "):
            parser.error("accounting fixture requires Xray 26.10.31")
    os.umask(0o077)
    for port in [ORIGIN_PORT, API_PORT, SERVER_PORT, *SOCKS.values()]:
        with socket.socket() as check:
            check.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            check.bind(("127.0.0.1", port))
    result = dict(source_commit=args.source_commit, upstream_commit="a4a3dff5b20c2faae567b742c172c7b95e75c083",
                  server_sha256=args.server_sha256, client_sha256=args.client_sha256,
                  loopback_only=True, quiescence_window_samples=5, cases=[])
    try:
        with http.server.ThreadingHTTPServer(("127.0.0.1", ORIGIN_PORT), Origin) as origin:
            threading.Thread(target=origin.serve_forever, daemon=True).start()
            try:
                for mode in ("vision", "mux"):
                    for reset in (False, True):
                        for _ in range(args.repeat):
                            with tempfile.TemporaryDirectory(prefix="mimas-accounting-") as directory:
                                fixture = AccountingFixture(args.server, args.client, Path(directory), mode, reset=reset)
                                try:
                                    case = fixture.tcp(args.flows)
                                    result["cases"].append(case)
                                    args.out.write_text(json.dumps(result, indent=2) + "\n")
                                    print(json.dumps(case), flush=True)
                                finally:
                                    fixture.close()
            finally:
                origin.shutdown()
    except Exception as error:
        # Never serialize private config/key-bearing subprocess stderr.
        result["aborted_error_type"] = type(error).__name__
        result["success"] = False
        args.out.write_text(json.dumps(result, indent=2) + "\n")
        raise SystemExit("accounting series aborted; partial output is not success") from None
    result["success"] = len(result["cases"]) == args.repeat * 4 and all(c["passed"] for c in result["cases"])
    args.out.write_text(json.dumps(result, indent=2) + "\n")
    if not result["success"]:
        raise SystemExit("accounting criteria failed; failed trials retained")


if __name__ == "__main__":
    main()
