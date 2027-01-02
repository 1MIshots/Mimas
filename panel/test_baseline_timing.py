"""Synthetic timing-harness tests; no Go, database, or mutation runs."""

import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import sys
import unittest
from unittest.mock import MagicMock, patch

import baseline_timing as bt


def output(*events):
    return "\n".join(json.dumps(dict(Package=bt.PACKAGE, **e)) for e in events)


PASSED = output({"Action": "pass", "Test": bt.TEST}, {"Action": "pass"})


class Evidence(unittest.TestCase):
    def test_explicit_test_and_package(self):
        self.assertTrue(bt.passed_test(PASSED))

    def test_missing_test_does_not_pass(self):
        self.assertFalse(bt.passed_test(output({"Action": "pass"})))

    def test_missing_package_does_not_pass(self):
        self.assertFalse(bt.passed_test(output({"Action": "pass", "Test": bt.TEST})))

    def test_wrong_package_does_not_pass(self):
        self.assertFalse(bt.passed_test(PASSED.replace(bt.PACKAGE, "different")))

    def test_skip_and_failure_do_not_pass(self):
        for action in ("skip", "fail"):
            self.assertFalse(bt.passed_test(PASSED + "\n" + output({"Action": action, "Test": bt.TEST})))

    def test_non_json_is_not_a_pass(self):
        for extra in ("garbage", "[]", "1", "null"):
            self.assertFalse(bt.passed_test(PASSED + "\n" + extra))


class ProcessGroup(unittest.TestCase):
    def test_starts_a_private_group_and_returns_the_result(self):
        process = MagicMock(pid=123, returncode=0)
        process.communicate.return_value = ("out", "err")
        process.__enter__.return_value = process
        with patch.object(bt.subprocess, "Popen", return_value=process) as popen:
            result = bt.bounded_run(["fake"], cwd="copy", env={}, text=True, capture_output=True, timeout=2)
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertEqual(result.stdout, "out")
        self.assertEqual(result.stderr, "err")
        self.assertEqual(result.returncode, 0)

    def test_timeout_kills_group_and_reaps_parent(self):
        process = MagicMock(pid=123)
        process.__enter__.return_value = process
        process.communicate.side_effect = [subprocess.TimeoutExpired("fake", 2), ("", "")]
        with patch.object(bt.subprocess, "Popen", return_value=process), patch.object(bt.os, "killpg") as kill:
            with self.assertRaises(subprocess.TimeoutExpired):
                bt.bounded_run(["fake"], cwd="copy", env={}, text=True, capture_output=True, timeout=2)
        kill.assert_called_once_with(123, bt.signal.SIGKILL)
        self.assertEqual(process.communicate.call_count, 2)

    @unittest.skipUnless(os.name == "posix", "POSIX diagnostic")
    def test_real_synthetic_child_does_not_survive_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "late-marker"
            child = "import time; from pathlib import Path; time.sleep(2); Path(" + repr(str(marker)) + ").write_text('late')"
            parent = "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', " + repr(child) + "]); print('started', flush=True); time.sleep(5)"
            with self.assertRaises(subprocess.TimeoutExpired):
                bt.bounded_run([sys.executable, "-c", parent], cwd=directory, env=os.environ.copy(), text=True, capture_output=True, timeout=0.5)
            time.sleep(2)
            self.assertFalse(marker.exists())

    def test_interruption_also_cleans_up(self):
        process = MagicMock(pid=123)
        process.__enter__.return_value = process
        process.communicate.side_effect = [KeyboardInterrupt(), ("", "")]
        with patch.object(bt.subprocess, "Popen", return_value=process), patch.object(bt.os, "killpg", side_effect=ProcessLookupError):
            with self.assertRaises(KeyboardInterrupt):
                bt.bounded_run(["fake"], cwd="copy", env={}, text=True, capture_output=True, timeout=2)
        self.assertEqual(process.communicate.call_count, 2)


class Pilot(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        for name in ("go.mod", "go.sum", "panel/internal/config/config_test.go", "agent/source.go", "panel/mutation_check.py", "panel/__pycache__/x"):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("synthetic unchanged\n")
        self.calls = []

    def fake_run(self, command, **kwargs):
        self.calls.append((command, kwargs))
        target = kwargs["cwd"]
        self.assertEqual((target / "agent/source.go").read_bytes(), (self.root / "agent/source.go").read_bytes())
        self.assertFalse((target / "panel/mutation_check.py").exists())
        self.assertFalse((target / "panel/__pycache__").exists())
        return subprocess.CompletedProcess(command, 0, PASSED, "")

    def test_repeated_copies_share_only_new_cache_and_are_removed(self):
        with patch.dict(os.environ, {"MIMAS_TEST_DATABASE_URL": "must-not-leak", "GOFLAGS": "untrusted"}):
            measured = bt.pilot(self.root, "/fake/go", runner=self.fake_run)
        self.assertTrue(measured["complete"])
        self.assertEqual(len(self.calls), 2)
        first, second = [k for _, k in self.calls]
        self.assertNotEqual(first["cwd"], second["cwd"])
        self.assertEqual(first["env"]["GOCACHE"], second["env"]["GOCACHE"])
        self.assertEqual(first["env"]["GOFLAGS"], "-trimpath")
        self.assertNotIn("MIMAS_TEST_DATABASE_URL", first["env"])
        self.assertFalse(first["cwd"].exists())
        self.assertFalse(Path(first["env"]["GOCACHE"]).exists())
        self.assertEqual(measured["cache_before"]["logical_bytes"], 0)
        self.assertTrue(all(e["copy_seconds"] >= 0 and e["test_seconds"] >= 0 for e in measured["runs"]))
        for command, kw in self.calls:
            self.assertEqual(command, ["/fake/go", "test", "-json", "./panel/internal/config", "-run", "^" + bt.TEST + "$", "-count=1"])
            self.assertEqual(kw["timeout"], 300)

    def test_later_checkout_edits_do_not_change_frozen_source(self):
        seen = []
        def changed_checkout(command, **kwargs):
            seen.append((kwargs["cwd"] / "agent/source.go").read_text())
            (self.root / "agent/source.go").write_text("later caller edit")
            return subprocess.CompletedProcess(command, 0, PASSED, "")
        result = bt.pilot(self.root, "/fake/go", runner=changed_checkout)
        self.assertEqual(seen, ["synthetic unchanged\n"] * 2)
        self.assertEqual(result["runs"][0]["copied"], result["runs"][1]["copied"])
        self.assertEqual(result["snapshot"], result["runs"][0]["copied"])

    def test_nonzero_stops_and_does_not_echo_output(self):
        def failed(*args, **kwargs):
            self.fake_run(*args, **kwargs)
            return subprocess.CompletedProcess(args[0], 1, PASSED, "secret")
        result = bt.pilot(self.root, "/fake/go", runs=3, runner=failed)
        self.assertFalse(result["complete"])
        self.assertEqual(len(result["runs"]), 1)
        self.assertEqual(result["runs"][0]["outcome"], "failed")
        self.assertNotIn("secret", json.dumps(result))

    def test_timeout_stops_and_cleans_up(self):
        def timed(*args, **kwargs):
            self.fake_run(*args, **kwargs)
            raise subprocess.TimeoutExpired(args[0], 1, output="secret")
        result = bt.pilot(self.root, "/fake/go", timeout=1, runner=timed)
        self.assertFalse(result["complete"])
        self.assertEqual(result["runs"][0]["outcome"], "timeout")
        self.assertFalse(self.calls[0][1]["cwd"].exists())
        self.assertNotIn("secret", json.dumps(result))

    def test_no_test_output_is_a_failure(self):
        result = bt.pilot(self.root, "/fake/go", runner=lambda *a, **k: subprocess.CompletedProcess(a[0], 0, "", ""))
        self.assertFalse(result["complete"])

    def test_bounds_refuse_before_tool_execution(self):
        for runs, timeout in ((0, 1), (4, 1), (1, 0), (1, 301), (True, 1)):
            with self.assertRaises(ValueError):
                bt.pilot(self.root, "/fake/go", runs, timeout, runner=self.fake_run)
        self.assertFalse(self.calls)

    def test_copy_failure_cleans_up(self):
        (self.root / "go.mod").unlink()
        with self.assertRaises(OSError):
            bt.pilot(self.root, "/fake/go", runner=self.fake_run)
        self.assertFalse(self.calls)

    def test_cli_rejects_relative_go_path(self):
        with contextlib.redirect_stderr(io.StringIO()) as captured:
            self.assertEqual(bt.main(["--go-bin", "fake"]), 2)
        self.assertNotIn("fake", captured.getvalue())

    def test_cli_propagates_measurement_outcome(self):
        for complete, code in ((True, 0), (False, 1)):
            with patch.object(bt, "pilot", return_value={"complete": complete}), contextlib.redirect_stdout(io.StringIO()) as captured:
                self.assertEqual(bt.main(["--go-bin", str(Path(__file__).resolve())]), code)
                self.assertEqual(json.loads(captured.getvalue()), {"complete": complete})


if __name__ == "__main__":
    unittest.main()
