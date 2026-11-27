"""Local-only slow origin and strict statistics for the A0-01 experiment."""

import argparse
import http.server
import json
import math
import sys
import time

CHUNK = b"x" * 16384
CHUNK_DELAY = 0.05
STREAM_BYTES = 64 * 1024 * 1024


class Origin(http.server.BaseHTTPRequestHandler):
    # Throttle at the origin, not at curl: otherwise Xray/socket buffers keep
    # feeding curl for seconds after the server has already been terminated.
    def do_GET(self):
        if self.path not in ("/small", "/stream"):
            self.send_error(404)
            return
        length = len(CHUNK) if self.path == "/small" else STREAM_BYTES
        self.send_response(200)
        self.send_header("Content-Length", str(length))
        self.end_headers()
        try:
            for offset in range(0, length, len(CHUNK)):
                self.wfile.write(CHUNK[: min(len(CHUNK), length - offset)])
                self.wfile.flush()
                if self.path == "/stream":
                    time.sleep(CHUNK_DELAY)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *_args):
        pass


def summarize(expected, samples):
    if expected < 1 or len(samples) != expected:
        raise ValueError(f"expected {expected} successful samples, got {len(samples)}")
    if any(type(value) is not int or value < 0 for value in samples):
        raise ValueError("samples must be nonnegative integer milliseconds")
    ordered = sorted(samples)

    def percentile(q):
        return ordered[math.ceil(q * len(ordered)) - 1]

    return dict(n=expected, min=ordered[0], p50=percentile(0.5),
                p95=percentile(0.95), p99=percentile(0.99), max=ordered[-1])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    origin = sub.add_parser("origin")
    origin.add_argument("port", type=int)
    stats = sub.add_parser("stats")
    stats.add_argument("expected", type=int)
    args = parser.parse_args()
    if args.command == "origin":
        with http.server.ThreadingHTTPServer(("127.0.0.1", args.port), Origin) as server:
            server.serve_forever()
    else:
        try:
            values = [int(line.strip()) for line in sys.stdin if line.strip()]
            print(json.dumps(summarize(args.expected, values), sort_keys=True))
        except ValueError as error:
            parser.exit(1, f"invalid measurement: {error}\n")


if __name__ == "__main__":
    main()
