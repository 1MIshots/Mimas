import http.client
import os
import shutil
import subprocess
import sys
import threading
import time
import tempfile
import unittest
from pathlib import Path

import session_tools as tools


class StatisticsTests(unittest.TestCase):
    def test_nearest_rank_and_tail_samples(self):
        # 25 observations: rank 24 is p95, rank 25 is p99. No interpolation.
        result = tools.summarize(25, list(range(25, 0, -1)))
        self.assertEqual(result, dict(n=25, min=1, p50=13, p95=24, p99=25, max=25))

    def test_failed_trials_cannot_disappear_from_percentiles(self):
        for expected, values in ((25, list(range(24))), (1, []), (0, []), (1, [-1])):
            with self.subTest(expected=expected, values=values):
                with self.assertRaises(ValueError):
                    tools.summarize(expected, values)

    def test_stats_command_fails_instead_of_printing_partial_success(self):
        process = subprocess.run(
            [sys.executable, str(Path(tools.__file__)), "stats", "25"],
            input="1\n2\n", text=True, capture_output=True, check=False)
        self.assertNotEqual(process.returncode, 0)
        self.assertEqual(process.stdout, "")


class OriginTests(unittest.TestCase):
    def setUp(self):
        self.server = tools.http.server.ThreadingHTTPServer(("127.0.0.1", 0), tools.Origin)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.connection = http.client.HTTPConnection(*self.server.server_address, timeout=3)

    def tearDown(self):
        self.connection.close()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def test_small_endpoint_proves_the_origin_is_healthy(self):
        self.connection.request("GET", "/small")
        response = self.connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.read(), tools.CHUNK)

    def test_payload_is_throttled_before_it_enters_xray_buffers(self):
        self.connection.request("GET", "/stream")
        response = self.connection.getresponse()
        self.assertEqual(response.status, 200)
        started = time.monotonic()
        self.assertEqual(len(response.read(len(tools.CHUNK) * 3)), len(tools.CHUNK) * 3)
        self.assertGreaterEqual(time.monotonic() - started, tools.CHUNK_DELAY * 1.5)
        self.assertEqual(int(response.getheader("Content-Length")), tools.STREAM_BYTES)


@unittest.skipUnless(shutil.which("bash"), "bash is required")
class ScriptPreflightTests(unittest.TestCase):
    def test_invalid_experiment_parameters_make_no_work_directory(self):
        script = Path(__file__).with_name("sessions.sh")
        for name, value in (("REPEAT", "0"), ("REPEAT", "oops"),
                            ("RESTART_REPEAT", "0"), ("USER_COUNT", "1")):
            with self.subTest(name=name, value=value), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                # Download must never be attempted for invalid parameters.
                curl = root / "curl"
                curl.write_text("#!/bin/sh\nexit 42\n")
                curl.chmod(0o700)
                work = root / "work"
                environment = dict(os.environ, WORKDIR=str(work), **{name: value})
                environment["PATH"] = str(root) + os.pathsep + os.environ["PATH"]
                # The timeout only guards against a hang. Git Bash on Windows was
                # observed to need more than 5 s to start under load (TimeoutExpired,
                # 2026-11-29); the assertions below are unchanged.
                process = subprocess.run(["bash", str(script)], env=environment,
                                         capture_output=True, text=True, timeout=30)
                self.assertNotEqual(process.returncode, 0)
                self.assertFalse(work.exists(), "invalid input must fail before creating state")


if __name__ == "__main__":
    unittest.main()
