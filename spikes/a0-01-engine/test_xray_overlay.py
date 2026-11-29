import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest

SCRIPT = Path(__file__).parent / "xray-selective/prepare.py"
spec = importlib.util.spec_from_file_location("mimas_xray_prepare", SCRIPT)
prepare = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prepare)


class OverlayTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="mimas-overlay-test-")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.source = self.directory / "source"
        self.source.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.tracked = self.source / "tracked.txt"
        self.tracked.write_text("before\n")
        self.other = self.source / "other.txt"
        self.other.write_bytes(b"other base\n")
        self.git("add", ".")
        self.git("commit", "-qm", "fixture")
        self.pin = self.git("rev-parse", "HEAD").decode().strip()
        self.tracked.write_text("after\n")
        self.patch = self.directory / "fixture.patch"
        self.patch.write_bytes(self.git("diff", "--binary"))
        self.tracked.write_text("before\n")
        self.overlay = self.directory / "overlay"
        self.overlay.mkdir()
        (self.overlay / "mimas.go.txt").write_text("package fixture\n")

    def git(self, *args):
        return subprocess.run(["git", "-c", "core.autocrlf=true", "-C", str(self.source), *args],
                              capture_output=True, check=True).stdout

    def apply(self, pin=None):
        prepare.apply_overlay(self.source, pin or self.pin, self.patch, self.overlay)

    def test_pinned_overlay_applies_and_can_be_repeated(self):
        self.apply()
        self.assertEqual(self.tracked.read_text(), "after\n")
        self.assertEqual(self.tracked.read_bytes(), b"after\n")
        self.assertEqual((self.source / "mimas.go").read_text(), "package fixture\n")
        self.apply()

    def test_wrong_upstream_pin_makes_no_changes(self):
        with self.assertRaises(ValueError):
            self.apply("0" * 40)
        self.assertEqual(self.tracked.read_text(), "before\n")

    def test_windows_line_endings_in_patch_do_not_change_its_meaning(self):
        self.patch.write_bytes(self.patch.read_bytes().replace(b"\n", b"\r\n"))
        self.apply()
        self.assertEqual(self.tracked.read_text(), "after\n")

    def test_build_requires_canonical_bytes_even_when_git_reports_clean(self):
        self.tracked.write_bytes(b"before\n")
        prepare.check_pristine_build_tree(self.source, self.pin)
        self.tracked.write_bytes(b"before\r\n")
        self.assertEqual(self.git("diff", "--binary"), b"")
        with self.assertRaises(ValueError):
            prepare.check_pristine_build_tree(self.source, self.pin)

    def test_build_rejects_wrong_source_pin_before_compilation(self):
        self.tracked.write_bytes(b"before\n")
        with self.assertRaises(ValueError):
            prepare.check_pristine_build_tree(self.source, "0" * 40)

    def test_build_rejects_even_ignored_untracked_source(self):
        self.tracked.write_bytes(b"before\n")
        (self.source / ".git/info/exclude").write_text("extra.go\n")
        extra = self.source / "extra.go"
        extra.write_text("package fixture\n")
        self.assertEqual(self.git("diff", "--binary"), b"")
        self.assertEqual(self.git("ls-files", "--others", "--exclude-standard"), b"")
        with self.assertRaises(ValueError):
            prepare.check_pristine_build_tree(self.source, self.pin)
        self.assertEqual(extra.read_text(), "package fixture\n")

    def test_unrelated_owner_edits_are_not_layered_into_reviewed_patch(self):
        self.other.write_text("owner draft\n")
        with self.assertRaises(ValueError):
            self.apply()
        self.assertEqual(self.tracked.read_text(), "before\n")
        self.assertEqual(self.other.read_text(), "owner draft\n")

    def test_staged_owner_edits_are_preserved(self):
        self.other.write_text("owner staged\n")
        self.git("add", "other.txt")
        with self.assertRaises(ValueError):
            self.apply()
        self.assertEqual(self.tracked.read_text(), "before\n")
        self.assertEqual(self.other.read_text(), "owner staged\n")

    def test_tracked_owner_edits_are_preserved(self):
        self.tracked.write_text("owner draft\n")
        with self.assertRaises(ValueError):
            self.apply()
        self.assertEqual(self.tracked.read_text(), "owner draft\n")
        self.assertFalse((self.source / "mimas.go").exists())

    def test_conflicting_untracked_overlay_is_refused_before_patch(self):
        (self.source / "mimas.go").write_text("owner draft\n")
        with self.assertRaises(ValueError):
            self.apply()
        self.assertEqual(self.tracked.read_text(), "before\n")
        self.assertEqual((self.source / "mimas.go").read_text(), "owner draft\n")
