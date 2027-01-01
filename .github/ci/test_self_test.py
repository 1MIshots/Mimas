"""Exercise the same Python self-test entry point used before the CI plan.

Only tiny temporary Python suites run. No mutation, Go or database is started.
"""

from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import self_test

ROOT = Path(__file__).resolve().parents[2]
SIMPLE = '''import unittest
class Case(unittest.TestCase):
    def test_synthetic(self):
        self.assertTrue(True)
'''


class EntryPoint(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mimas-self-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / ".github/ci").mkdir(parents=True)
        (self.root / "panel").mkdir()
        (self.root / "outside").mkdir()
        shutil.copyfile(ROOT / ".github/ci/self_test.py", self.root / ".github/ci/self_test.py")
        for directory, names in self_test.SUITES:
            for name in names:
                self.path(directory, name).write_text(SIMPLE, encoding="utf-8")

    def path(self, directory, name):
        return self.root / directory / (name + ".py")

    def run_entry(self):
        env = dict(os.environ, PYTHONPATH="", PYTHONDONTWRITEBYTECODE="1")
        return subprocess.run([sys.executable, str(self.root / ".github/ci/self_test.py")],
                              cwd=self.root / "outside", env=env, capture_output=True,
                              text=True, timeout=15)

    def test_all_explicit_suites_pass_from_another_directory(self):
        result = self.run_entry()
        self.assertEqual(result.returncode, 0, result.stderr)
        n = sum(len(names) for _, names in self_test.SUITES)
        self.assertIn("Ran %d tests" % n, result.stderr)

    def test_each_missing_module_fails_instead_of_running_zero_tests(self):
        for directory, names in self_test.SUITES:
            for name in names:
                with self.subTest(module=name):
                    path = self.path(directory, name)
                    source = path.read_text(encoding="utf-8")
                    path.unlink()
                    result = self.run_entry()
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("missing or repeated self-test module: " + name, result.stderr)
                    path.write_text(source, encoding="utf-8")

    def test_each_empty_module_fails(self):
        for directory, names in self_test.SUITES:
            for name in names:
                with self.subTest(module=name):
                    path = self.path(directory, name)
                    path.write_text("# no tests\n", encoding="utf-8")
                    result = self.run_entry()
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("empty self-test module: " + name, result.stderr)
                    path.write_text(SIMPLE, encoding="utf-8")

    def test_import_error_is_failure(self):
        self.path("panel", "test_mutation_audit").write_text(
            "import no_such_mimas_test_dependency\n", encoding="utf-8")
        result = self.run_entry()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ERROR:", result.stderr)
        self.assertIn("test_mutation_audit", result.stderr)

    def test_shadowed_module_is_not_accepted(self):
        self.path("panel", "test_mutation_select").write_text(
            "import sys, types\n"
            "m = types.ModuleType('test_mutation_audit')\n"
            "m.__file__ = '/not-the-checkout/test_mutation_audit.py'\n"
            "sys.modules['test_mutation_audit'] = m\n" + SIMPLE,
            encoding="utf-8")
        result = self.run_entry()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unexpected self-test module origin: test_mutation_audit", result.stderr)

    def test_syntax_error_is_failure(self):
        self.path("panel", "test_mutation_receipts").write_text("def broken(:\n", encoding="utf-8")
        result = self.run_entry()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("SyntaxError", result.stderr)

    def test_failing_assertion_is_failure(self):
        self.path("panel", "test_baseline_timing").write_text(
            SIMPLE.replace("self.assertTrue(True)", "self.assertTrue(False)"), encoding="utf-8")
        result = self.run_entry()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("FAIL:", result.stderr)

    def test_raised_test_error_is_failure(self):
        self.path("panel", "test_receipt_contract_scenarios").write_text(
            SIMPLE.replace("self.assertTrue(True)", "raise RuntimeError('synthetic')"), encoding="utf-8")
        result = self.run_entry()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ERROR:", result.stderr)

    def test_every_named_module_really_runs(self):
        for directory, names in self_test.SUITES:
            for name in names:
                marker = self.root / (name + ".ran")
                self.path(directory, name).write_text(
                    SIMPLE.replace("self.assertTrue(True)",
                                   "__import__('pathlib').Path(%r).write_text('ran')" % str(marker)),
                    encoding="utf-8")
        result = self.run_entry()
        self.assertEqual(result.returncode, 0, result.stderr)
        for _, names in self_test.SUITES:
            for name in names:
                self.assertEqual((self.root / (name + ".ran")).read_text(), "ran")


class Wiring(unittest.TestCase):
    def test_manifest_is_unique_and_covers_each_current_python_suite(self):
        seen = []
        for directory, names in self_test.SUITES:
            self.assertEqual(set(names), {p.stem for p in (ROOT / directory).glob("test_*.py")})
            seen.extend(names)
        self.assertEqual(len(seen), len(set(seen)))

    def test_manifest_explicitly_includes_panel_tooling(self):
        self.assertEqual(dict(self_test.SUITES)["panel"], (
            "test_mutation_select", "test_mutation_audit", "test_baseline_timing",
            "test_mutation_receipts", "test_receipt_contract_scenarios",
            "test_mutation_partition", "test_mutation_metadata",
            "test_mutation_partition_independent", "test_mutation_metadata_independent",
            "test_mutation_collect", "test_mutation_collect_independent",
            "test_mutation_transport", "test_mutation_transport_independent",
            "test_mutation_provider", "test_mutation_provider_independent",
            "test_mutation_producer", "test_mutation_producer_independent",
            "test_mutation_archive_digest", "test_mutation_digest_independent",
            "test_mutation_process_provider", "test_mutation_process_provider_independent",
            "test_mutation_orchestration", "test_mutation_orchestration_independent"))

    def test_workflow_runs_the_entrypoint_before_planning_without_a_gate(self):
        workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        selftest = workflow.split("      - name: Self-test of the CI scripts and Panel tooling\n", 1)[1]
        block, plan = selftest.split("      - name: Plan\n", 1)
        self.assertEqual(block, "        run: |\n"
                               "          python3 -m unittest discover -s .github/ci -p 'test_*.py'\n"
                               "          python3 .github/ci/self_test.py\n")
        self.assertIn("python3 .github/ci/changes.py", plan)
        self.assertEqual(workflow.count("python3 .github/ci/self_test.py"), 1)


if __name__ == "__main__":
    unittest.main()
