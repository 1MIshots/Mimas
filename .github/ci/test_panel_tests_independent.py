"""Independent, inert end-to-end checks for the Panel test CLI.

The fake Go executable records complete argv/environment and never starts Go,
PostgreSQL, a mutation runner, or network activity.
"""

import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / ".github/ci/panel_tests.py"
PREFIX = "github.com/1mishots/mimas/panel"
SCHEMA = PREFIX + "/internal/schema"
E2E = PREFIX + "/e2e"
PACKAGES = [PREFIX + "/cmd/mimas-panel", SCHEMA, E2E,
            PREFIX + "/internal/backup", PREFIX + "/e2e_extra",
            PREFIX + "/e2e/subpackage"]
SYNTHETIC_URL = "postgres://synthetic.invalid/unused"

FAKE_GO = r'''#!PYTHON
import json, os, sys, time
from pathlib import Path
args = sys.argv[1:]
root = Path(os.environ["FIXTURE_ROOT"])
with (root / "calls").open("a") as out:
    out.write(json.dumps({"args": args,
                          "required": os.environ.get("MIMAS_TEST_DATABASE_REQUIRED"),
                          "url": os.environ.get("MIMAS_TEST_DATABASE_URL")}) + "\n")
if args == ["list", "./panel/..."]:
    sys.stdout.write((root / "inventory").read_text())
    sys.exit(int(os.environ.get("FIXTURE_LIST_EXIT", "0")))
if args[:4] != ["test", "-race", "-count=1", "-v"]:
    sys.exit(91)
# Detect overlap if the caller ever starts the groups without waiting.
try:
    fd = os.open(root / "active", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
except FileExistsError:
    (root / "overlap").write_text("overlap")
    sys.exit(92)
try:
    time.sleep(0.01)
    code = os.environ.get("FIXTURE_SCHEMA_EXIT" if args[4:] == ["SCHEMA"]
                          else "FIXTURE_REMAINDER_EXIT", "0")
finally:
    os.close(fd)
    (root / "active").unlink()
sys.exit(int(code))
'''.replace("#!PYTHON", "#!" + sys.executable).replace('"SCHEMA"', repr(SCHEMA))


class IndependentPanelCLI(unittest.TestCase):
    def run_cli(self, inventory=None, *, values=None, remove=()):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "go").write_text(FAKE_GO)
            (root / "go").chmod(0o700)
            (root / "inventory").write_text(
                "\n".join(PACKAGES) + "\n" if inventory is None else inventory)
            env = dict(os.environ)
            # Keep ambient Go flags from making these fixtures machine-dependent.
            for key in list(env):
                if key.startswith("FIXTURE_"):
                    del env[key]
            env.update(PATH=str(root), FIXTURE_ROOT=str(root),
                       MIMAS_TEST_DATABASE_REQUIRED="1",
                       MIMAS_TEST_DATABASE_URL=SYNTHETIC_URL)
            env.update(values or {})
            for key in remove:
                env.pop(key, None)
            result = subprocess.run([sys.executable, str(SCRIPT)], cwd=ROOT,
                                    env=env, text=True, capture_output=True,
                                    timeout=10)
            calls = [json.loads(row) for row in (root / "calls").read_text().splitlines()] \
                if (root / "calls").exists() else []
            return result, calls, (root / "overlap").exists()

    def assert_rejected_before_tests(self, inventory, **kwargs):
        result, calls, overlap = self.run_cli(inventory, **kwargs)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(any(c["args"][0] == "test" for c in calls), calls)
        self.assertFalse(overlap)

    def test_exact_once_original_inventory_only_exact_e2e_excluded(self):
        result, calls, overlap = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(calls[0]["args"], ["list", "./panel/..."])
        tests = calls[1:]
        self.assertEqual(len(tests), 2)
        self.assertEqual(tests[0]["args"], ["test", "-race", "-count=1", "-v", SCHEMA])
        remaining = [p for p in PACKAGES if p not in (SCHEMA, E2E)]
        self.assertEqual(tests[1]["args"], ["test", "-race", "-count=1", "-v"] + remaining)
        actual = [p for c in tests for p in c["args"][4:]]
        self.assertCountEqual(actual, [p for p in PACKAGES if p != E2E])
        self.assertEqual(len(actual), len(set(actual)))
        self.assertFalse(overlap)
        for c in calls:
            self.assertEqual(c["required"], "1")
            self.assertEqual(c["url"], SYNTHETIC_URL)

    def test_schema_at_end_is_still_completed_before_remainder(self):
        result, calls, overlap = self.run_cli("\n".join(PACKAGES[2:] + PACKAGES[:2]) + "\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(calls[1]["args"][4:], [SCHEMA])
        self.assertFalse(overlap)

    def test_schema_failure_does_not_skip_other_packages_or_pass(self):
        result, calls, overlap = self.run_cli(values={"FIXTURE_SCHEMA_EXIT": "37"})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(calls), 3)
        self.assertEqual(calls[2]["args"][4:], [p for p in PACKAGES if p not in (SCHEMA, E2E)])
        self.assertFalse(overlap)

    def test_remainder_failure_is_not_overwritten_by_schema_success(self):
        result, calls, overlap = self.run_cli(values={"FIXTURE_REMAINDER_EXIT": "38"})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(calls), 3)
        self.assertFalse(overlap)

    def test_both_failures_stay_nonzero(self):
        result, calls, _ = self.run_cli(values={"FIXTURE_SCHEMA_EXIT": "37", "FIXTURE_REMAINDER_EXIT": "38"})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(calls), 3)

    def test_partial_list_output_with_error_never_runs_tests(self):
        self.assert_rejected_before_tests("\n".join(PACKAGES), values={"FIXTURE_LIST_EXIT": "3"})

    def test_empty_list_is_not_an_implicit_current_directory_test(self):
        self.assert_rejected_before_tests("")

    def test_missing_schema_is_rejected(self):
        self.assert_rejected_before_tests("\n".join(p for p in PACKAGES if p != SCHEMA))

    def test_missing_e2e_is_rejected_instead_of_silently_changing_scope(self):
        self.assert_rejected_before_tests("\n".join(p for p in PACKAGES if p != E2E))

    def test_no_remainder_is_rejected(self):
        self.assert_rejected_before_tests(SCHEMA + "\n" + E2E + "\n")

    def test_duplicate_rows_never_count_as_coverage(self):
        for p in PACKAGES:
            with self.subTest(package=p):
                self.assert_rejected_before_tests("\n".join(PACKAGES + [p]))

    def test_foreign_malformed_and_option_rows_fail_closed(self):
        for p in ["github.com/other/panel/internal/a", PREFIX + "-other/internal/a",
                  PREFIX + "/../schema", PREFIX + "/internal//x", "-run=^$",
                  "./panel/internal/schema", PREFIX + "/internal/x;echo", PREFIX + "/internal/x y"]:
            with self.subTest(row=p):
                self.assert_rejected_before_tests("\n".join(PACKAGES + [p]))

    def test_required_database_flag_cannot_be_missing_empty_or_false(self):
        for value in [None, "", "0", "true", " 1"]:
            with self.subTest(value=value):
                values = {} if value is None else {"MIMAS_TEST_DATABASE_REQUIRED": value}
                remove = ("MIMAS_TEST_DATABASE_REQUIRED",) if value is None else ()
                result, calls, _ = self.run_cli(values=values, remove=remove)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(calls, calls)

    def test_database_url_cannot_be_missing_empty_or_blank(self):
        for value in [None, "", " \t"]:
            with self.subTest(value=value):
                values = {} if value is None else {"MIMAS_TEST_DATABASE_URL": value}
                remove = ("MIMAS_TEST_DATABASE_URL",) if value is None else ()
                result, calls, _ = self.run_cli(values=values, remove=remove)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(calls, calls)

    def test_blank_or_control_rows_are_not_silently_removed(self):
        for row in ["", " ", "\t", "\x00"]:
            with self.subTest(row=repr(row)):
                self.assert_rejected_before_tests("\n".join(PACKAGES[:2] + [row] + PACKAGES[2:]) + "\n")

    def test_missing_go_executable_fails_closed_before_tests(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, PATH=tmp, MIMAS_TEST_DATABASE_REQUIRED="1",
                       MIMAS_TEST_DATABASE_URL=SYNTHETIC_URL)
            result = subprocess.run([sys.executable, str(SCRIPT)], cwd=ROOT, env=env,
                                    text=True, capture_output=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)

    def test_signal_return_aborts_before_any_later_group(self):
        spec = importlib.util.spec_from_file_location("independent_panel_tests", SCRIPT)
        runner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(runner)
        listed = subprocess.CompletedProcess(["go", "list", "./panel/..."], 0,
                                              stdout="\n".join(PACKAGES) + "\n")
        interrupted = subprocess.CompletedProcess(["go", "test"], -15)
        with mock.patch.dict(os.environ, {"MIMAS_TEST_DATABASE_REQUIRED": "1",
                                         "MIMAS_TEST_DATABASE_URL": SYNTHETIC_URL}), \
                mock.patch.object(runner.subprocess, "run", side_effect=[listed, interrupted]) as call, \
                mock.patch("sys.stdout", new_callable=io.StringIO), \
                mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertNotEqual(runner.main([]), 0)
        self.assertEqual(call.call_count, 2)

    def test_workflow_uses_real_entry_point_and_preserves_separate_e2e(self):
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        self.assertEqual(workflow.count("run: python3 .github/ci/panel_tests.py"), 1)
        section = workflow.split("  panel:\n", 1)[1].split("\n  xray-selective:", 1)[0]
        self.assertIn("timeout-minutes: 30", section)
        ordinary, e2e = section.split("      - name: Deployment and restart test", 1)
        self.assertIn("MIMAS_TEST_DATABASE_REQUIRED: '1'", ordinary)
        self.assertIn("MIMAS_TEST_DATABASE_URL:", ordinary)
        self.assertIn("run: go test -race -count=1 -v ./panel/e2e", e2e)
        self.assertIn("MIMAS_TEST_RESTART_DB_CMD: docker restart", e2e)
        self.assertIn("MUTATIONS: ${{ needs.changes.outputs.mutations }}", e2e)
        self.assertIn("run: python3 .github/ci/verdict.py", workflow)


if __name__ == "__main__":
    unittest.main()
