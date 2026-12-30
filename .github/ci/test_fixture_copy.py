"""Regression tests for the unchanged CI baseline's exact input preparation.

Only copies and ordinary Python tests run. The mutation runner is not imported
or executed. The targeted baseline below deliberately excludes this test module
so that a prepared baseline never recursively prepares another full baseline.
"""

from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixture_copy import PARTS, ROOT, prepare_fixture


class CopyInputs(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mimas-copy-inputs-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "source"
        self.root.mkdir()
        self.target = Path(self.temp.name) / "target"
        self.target.mkdir()
        for part in PARTS:
            path = self.root / part
            if part in (".github", "agent", "docs", "panel", "web"):
                path.mkdir()
                (path / "kept.txt").write_bytes(b"directory input\n")
            else:
                path.write_bytes(b"exact input\r\n")

    def test_exact_input_set_adds_module_without_broadening_checkout(self):
        self.assertEqual(PARTS, (".github", "agent", "docs", "panel", "web",
                                "CHANGELOG.md", "README.md", "CLAUDE.md", "go.mod"))
        for part in (".git", "credentials", "private.key", "go.sum"):
            (self.root / part).write_text("not a fixture input")
        prepare_fixture(self.target, self.root)
        self.assertEqual({p.name for p in self.target.iterdir()}, set(PARTS))

    def test_module_bytes_are_not_reconstructed_or_normalized(self):
        source = b"module fixture.invalid/test\r\n\ngo 1.27.0\r\n\ntoolchain go1.27.4\r\n"
        (self.root / "go.mod").write_bytes(source)
        prepare_fixture(self.target, self.root)
        self.assertEqual((self.target / "go.mod").read_bytes(), source)

    def test_missing_module_fails_instead_of_skipping_or_synthesizing(self):
        (self.root / "go.mod").unlink()
        with self.assertRaises(FileNotFoundError):
            prepare_fixture(self.target, self.root)
        self.assertFalse((self.target / "go.mod").exists())

    def test_missing_other_required_input_still_fails(self):
        (self.root / "README.md").unlink()
        with self.assertRaises(FileNotFoundError):
            prepare_fixture(self.target, self.root)

    def test_node_modules_are_not_copied(self):
        modules = self.root / "web/node_modules/example"
        modules.mkdir(parents=True)
        (modules / "ignored.txt").write_text("ignored")
        prepare_fixture(self.target, self.root)
        self.assertFalse((self.target / "web/node_modules").exists())
        self.assertEqual((self.target / "web/kept.txt").read_bytes(), b"directory input\n")


class ActualUnmodifiedBaseline(unittest.TestCase):
    def run_baseline(self, target):
        # Same unittest discovery executable/flags as the original CI baseline,
        # narrowed only to the existing Go setup test to prevent recursion.
        return subprocess.run(
            [sys.executable, "-m", "unittest", "discover", "-s", ".github/ci",
             "-p", "test_go_setup_workflow.py"], cwd=target,
            capture_output=True, text=True, timeout=30)

    def test_prepared_baseline_reads_actual_module_and_passes(self):
        with tempfile.TemporaryDirectory(prefix="mimas-unmodified-baseline-") as temporary:
            target = Path(temporary)
            prepare_fixture(target, ROOT)
            self.assertEqual((target / "go.mod").read_bytes(), (ROOT / "go.mod").read_bytes())
            result = self.run_baseline(target)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn("Ran 11 tests", result.stderr)

    def test_baseline_without_module_fails_with_the_original_error(self):
        with tempfile.TemporaryDirectory(prefix="mimas-unmodified-missing-module-") as temporary:
            target = Path(temporary)
            prepare_fixture(target, ROOT)
            (target / "go.mod").unlink()
            result = self.run_baseline(target)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("FileNotFoundError", result.stderr)
            self.assertIn("test_single_version_source_and_project_cap_unchanged", result.stderr)
            self.assertIn("go.mod", result.stderr)


if __name__ == "__main__":
    unittest.main()
