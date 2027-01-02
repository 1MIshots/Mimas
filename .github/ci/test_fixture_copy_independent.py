"""Independent tests of fixture preparation; never execute the mutation runner.

The nested baseline deliberately selects the existing Go workflow suite, not
all tests, so a copied copy of this module cannot recursively run itself.
"""

import ast
import hashlib
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixture_copy

ROOT = Path(__file__).resolve().parents[2]
EXPECTED = (".github", "agent", "docs", "panel", "web", "CHANGELOG.md", "README.md", "CLAUDE.md", "go.mod")


class CopyContract(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mimas-independent-copy-")
        self.addCleanup(self.temp.cleanup)
        self.area = Path(self.temp.name)
        self.source = self.area / "source"
        self.target = self.area / "target"
        self.source.mkdir()
        self.target.mkdir()
        for part in EXPECTED:
            path = self.source / part
            if part in EXPECTED[:5]:
                path.mkdir()
                (path / "sentinel").write_bytes((part + "\n").encode())
            else:
                path.write_bytes((part + "\n\x00\xff\r\n").encode("latin1"))

    def prepare(self):
        return fixture_copy.prepare_fixture(self.target, root=self.source)

    def test_exact_input_scope_and_nontext_module_bytes(self):
        (self.source / ".env").write_text("not a fixture input")
        (self.source / "unrelated-root").mkdir()
        (self.source / "unrelated-root/secret").write_text("not copied")
        source_module = (self.source / "go.mod").read_bytes()
        self.prepare()
        self.assertEqual({p.name for p in self.target.iterdir()}, set(EXPECTED))
        self.assertEqual((self.target / "go.mod").read_bytes(), source_module)
        self.assertEqual((self.source / "go.mod").read_bytes(), source_module)
        for part in EXPECTED[:5]:
            self.assertEqual((self.target / part / "sentinel").read_bytes(), (self.source / part / "sentinel").read_bytes())

    def test_missing_module_never_produces_a_successful_fixture(self):
        (self.source / "go.mod").unlink()
        with self.assertRaises(FileNotFoundError):
            self.prepare()
        self.assertFalse((self.target / "go.mod").exists())

    def test_missing_original_input_is_not_silently_dropped(self):
        (self.source / "README.md").unlink()
        with self.assertRaises(FileNotFoundError):
            self.prepare()

    def test_nested_node_modules_are_excluded_but_other_data_is_kept(self):
        (self.source / "web/deep/node_modules").mkdir(parents=True)
        (self.source / "web/deep/node_modules/unwanted").write_text("not copied")
        (self.source / "web/deep/fixture").write_text("keep")
        self.prepare()
        self.assertFalse((self.target / "web/deep/node_modules").exists())
        self.assertEqual((self.target / "web/deep/fixture").read_text(), "keep")

    def test_explicit_root_does_not_accidentally_copy_the_real_checkout(self):
        self.prepare()
        self.assertEqual((self.target / ".github/sentinel").read_text(), ".github\n")
        self.assertFalse((self.target / ".github/workflows/ci.yml").exists())

class ActualBaseline(unittest.TestCase):
    def test_real_preparation_preserves_module_and_runs_existing_workflow_tests(self):
        before = hashlib.sha256((ROOT / "go.mod").read_bytes()).hexdigest()
        with tempfile.TemporaryDirectory(prefix="mimas-independent-real-copy-") as temporary:
            target = Path(temporary)
            fixture_copy.prepare_fixture(target, root=ROOT)
            self.assertEqual(hashlib.sha256((target / "go.mod").read_bytes()).hexdigest(), before)
            command = [sys.executable, "-m", "unittest", "discover", "-s", ".github/ci", "-p", "test_go_setup_workflow.py"]
            result = subprocess.run(command, cwd=target, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Ran 11 tests", result.stderr)
            # This removes only fixture data, not a protection or source code.
            (target / "go.mod").unlink()
            result = subprocess.run(command, cwd=target, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("FileNotFoundError", result.stderr)
            self.assertIn("test_single_version_source_and_project_cap_unchanged", result.stderr)
        self.assertEqual(hashlib.sha256((ROOT / "go.mod").read_bytes()).hexdigest(), before)

    def test_prepared_module_directory_is_not_treated_as_a_valid_version_file(self):
        with tempfile.TemporaryDirectory(prefix="mimas-independent-module-type-") as temporary:
            target = Path(temporary)
            fixture_copy.prepare_fixture(target, root=ROOT)
            (target / "go.mod").unlink()
            (target / "go.mod").mkdir()
            result = subprocess.run(
                [sys.executable, "-m", "unittest", "discover", "-s", ".github/ci", "-p", "test_go_setup_workflow.py"],
                cwd=target, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
            self.assertIn("IsADirectoryError", result.stderr)

    def test_runner_uses_shared_preparation_before_baseline(self):
        tree = ast.parse((ROOT / ".github/ci/mutation_check.py").read_text())
        main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
        calls = [n for n in ast.walk(main) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "prepare_fixture"]
        self.assertEqual(len(calls), 1)
        baseline = next(n for n in ast.walk(main) if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "baseline" for t in n.targets))
        self.assertLess(calls[0].lineno, baseline.lineno)
        self.assertEqual(len(calls[0].args), 2)
        self.assertIsInstance(calls[0].args[0], ast.Name)
        self.assertEqual(calls[0].args[0].id, "target")
        self.assertIsInstance(calls[0].args[1], ast.Name)
        self.assertEqual(calls[0].args[1].id, "ROOT")


if __name__ == "__main__":
    unittest.main()
