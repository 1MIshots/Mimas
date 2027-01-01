"""Inert package runner tests. No Go, database or network is invoked."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import panel_tests


ROOT = Path(__file__).resolve().parents[2]
P = panel_tests.PANEL
INVENTORY = (P + "/internal/backup", panel_tests.E2E,
             P + "/cmd/mimas-panel", panel_tests.SCHEMA, P + "/internal/crypto")


class InventoryTests(unittest.TestCase):
    def test_exact_once_in_original_order(self):
        schema, remaining = panel_tests.partition("\n".join(INVENTORY) + "\n")
        self.assertEqual(schema, (panel_tests.SCHEMA,))
        self.assertEqual(remaining, (INVENTORY[0], INVENTORY[2], INVENTORY[4]))
        self.assertCountEqual((*schema, *remaining, panel_tests.E2E), INVENTORY)

    def test_future_package_and_panel_root_not_dropped(self):
        rows = (*INVENTORY, P, P + "/new-package.v2")
        schema, rest = panel_tests.partition("\n".join(rows))
        self.assertCountEqual((*schema, *rest, panel_tests.E2E), rows)

    def test_invalid_missing_duplicate_empty_and_foreign(self):
        invalid = ["", "\n", "\n".join(row for row in INVENTORY if row != panel_tests.SCHEMA),
                   "\n".join(row for row in INVENTORY if row != panel_tests.E2E),
                   "\n".join((panel_tests.SCHEMA, panel_tests.E2E))]
        for extra in (INVENTORY[0], panel_tests.SCHEMA, panel_tests.E2E, "\n",
                      P + "-foreign/test", P + "/../foreign", P + "/./x",
                      P + "/x y", P + "/x\ty", P + "/x//y", P + "/x/",
                      "-run=skip", P + "/bad\r", " github.com/x/panel"):
            invalid.append("\n".join((*INVENTORY, extra)))
        for output in invalid:
            with self.subTest(output=output), self.assertRaises(panel_tests.InventoryError):
                panel_tests.partition(output)


class EntrypointTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name)
        self.events = self.path / "events.jsonl"
        # A harmless actual executable models Go's entry point. End events
        # prove that schema completed before the other command was started.
        fake = self.path / "go"
        fake.write_text("#!" + sys.executable + "\n" + '''
import json, os, sys
args = sys.argv[1:]
def event(kind):
    with open(os.environ["EVENTS"], "a") as out:
        out.write(json.dumps({"kind": kind, "argv": args,
            "required": os.environ.get("MIMAS_TEST_DATABASE_REQUIRED"),
            "url": os.environ.get("MIMAS_TEST_DATABASE_URL")}) + "\\n")
event("start")
if args == ["list", "./panel/..."]:
    sys.stdout.write(os.environ["INVENTORY"])
    code = int(os.environ.get("LIST_EXIT", "0"))
elif args[:1] == ["test"]:
    code = int(os.environ.get("SCHEMA_EXIT" if args[-1].endswith("/internal/schema") else "REST_EXIT", "0"))
else:
    code = 99
event("end")
sys.exit(code)
''', encoding="utf-8")
        fake.chmod(0o700)
        self.env = {"PATH": str(self.path), "EVENTS": str(self.events),
                    "INVENTORY": "\n".join(INVENTORY) + "\n",
                    "MIMAS_TEST_DATABASE_REQUIRED": "1",
                    "MIMAS_TEST_DATABASE_URL": "postgres://synthetic.invalid/unused"}

    def run_script(self, overrides=None, args=()):
        env = self.env | (overrides or {})
        return subprocess.run([sys.executable, str(ROOT / ".github/ci/panel_tests.py"), *args],
                              cwd=ROOT, env=env, capture_output=True, text=True, timeout=10)

    def read_events(self):
        return [json.loads(row) for row in self.events.read_text().splitlines()] if self.events.exists() else []

    def test_cli_complete_inventory_flags_environment_and_waiting(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        events = self.read_events()
        self.assertEqual([e["kind"] for e in events], ["start", "end"] * 3)
        starts = events[::2]
        self.assertEqual(starts[0]["argv"], ["list", "./panel/..."])
        self.assertEqual(starts[1]["argv"], ["test", "-race", "-count=1", "-v", panel_tests.SCHEMA])
        self.assertEqual(starts[2]["argv"], ["test", "-race", "-count=1", "-v", INVENTORY[0], INVENTORY[2], INVENTORY[4]])
        for event in starts:
            self.assertEqual(event["required"], "1")
            self.assertEqual(event["url"], self.env["MIMAS_TEST_DATABASE_URL"])

    def test_either_or_both_fail_propagates_and_runs_both_partitions(self):
        for schema, rest in ((7, 0), (0, 9), (7, 9), (-1, 0)):
            with self.subTest(schema=schema, rest=rest):
                self.events.unlink(missing_ok=True)
                result = self.run_script({"SCHEMA_EXIT": str(schema), "REST_EXIT": str(rest)})
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(len(self.read_events()), 6)

    def test_partial_listing_nonzero_never_runs_test(self):
        result = self.run_script({"LIST_EXIT": "1"})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(len(self.read_events()), 2)

    def test_invalid_inventory_never_runs_test(self):
        for output in ("", "\n".join((*INVENTORY, INVENTORY[0])), panel_tests.SCHEMA):
            with self.subTest(output=output):
                self.events.unlink(missing_ok=True)
                self.assertNotEqual(self.run_script({"INVENTORY": output}).returncode, 0)
                self.assertEqual(len(self.read_events()), 2)

    def test_missing_database_environment_never_lists(self):
        for field in ("MIMAS_TEST_DATABASE_REQUIRED", "MIMAS_TEST_DATABASE_URL"):
            with self.subTest(field=field):
                result = self.run_script({field: ""})
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(self.read_events(), [])
                self.assertNotIn("postgres://", result.stdout + result.stderr)

    def test_no_cli_overrides(self):
        self.assertNotEqual(self.run_script(args=("--skip-schema",)).returncode, 0)
        self.assertEqual(self.read_events(), [])

    def test_missing_go_fails_closed(self):
        (self.path / "go").unlink()
        self.assertNotEqual(self.run_script().returncode, 0)

    def test_signalled_go_does_not_dispatch_other_partition(self):
        results = [subprocess.CompletedProcess([], 0, self.env["INVENTORY"]),
                   subprocess.CompletedProcess([], -15)]
        with mock.patch.dict(os.environ, self.env), mock.patch.object(
                panel_tests.subprocess, "run", side_effect=results) as run:
            self.assertNotEqual(panel_tests.main([]), 0)
            self.assertEqual(run.call_count, 2)

    def test_workflow_uses_entrypoint_preserves_required_db_and_next_e2e(self):
        workflow = (ROOT / ".github/workflows/ci.yml").read_text()
        panel = workflow.split("\n  panel:\n", 1)[1].split("\n  xray-selective:\n", 1)[0]
        step = panel.split("      - name: Panel tests against PostgreSQL 18", 1)[1].split("      - name:", 1)[0]
        self.assertIn("MIMAS_TEST_DATABASE_REQUIRED: '1'", step)
        self.assertIn("MIMAS_TEST_DATABASE_URL: postgres://", step)
        self.assertIn("run: python3 .github/ci/panel_tests.py", step)
        self.assertEqual(panel.count("run: python3 .github/ci/panel_tests.py"), 1)
        self.assertIn("timeout-minutes: 30", panel)
        self.assertIn("run: go test -race -count=1 -v ./panel/e2e", panel)


if __name__ == "__main__":
    unittest.main()
