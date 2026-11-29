"""Check patch/build provenance guards in disposable Python/Git fixtures."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
CASES = [
    ("overlay requires reviewed source pin", 'def apply_overlay(source, expected_pin, patch_path, overlay_root):\n    source = Path(source).resolve()\n    if git(source, "rev-parse", "HEAD").decode().strip() != expected_pin:',
     'def apply_overlay(source, expected_pin, patch_path, overlay_root):\n    source = Path(source).resolve()\n    if False:', "test_wrong_upstream_pin_makes_no_changes"),
    ("stock baseline requires reviewed source pin", 'def check_pristine_build_tree(source, expected_pin):\n    source = Path(source).resolve()\n    if git(source, "rev-parse", "HEAD").decode().strip() != expected_pin:',
     'def check_pristine_build_tree(source, expected_pin):\n    source = Path(source).resolve()\n    if False:', "test_build_rejects_wrong_source_pin_before_compilation"),
    ("staged owner edits are not accepted", 'if git(source, "diff", "--cached", "--binary"):', "if False:", "test_staged_owner_edits_are_preserved"),
    ("unrelated owner edits are not accepted", "if current and current != patch:", "if False:", "test_unrelated_owner_edits_are_not_layered_into_reviewed_patch"),
    ("conflicting untracked source is not overwritten", 'if target.exists() and target.read_text(encoding="utf-8") != contents:', "if False:", "test_conflicting_untracked_overlay_is_refused_before_patch"),
    ("canonical source bytes checked beyond git status", 'if hashlib.sha1(blob, usedforsecurity=False).hexdigest().encode() != expected:', "if False:", "test_build_requires_canonical_bytes_even_when_git_reports_clean"),
    ("ignored untracked files cannot alter the baseline", 'if git(source, "ls-files", "--others", "-z"):', "if False:", "test_build_rejects_even_ignored_untracked_source"),
]


def run(directory, test):
    return subprocess.run([sys.executable, "-B", "-m", "unittest", "test_xray_overlay.OverlayTests." + test],
                          cwd=directory, capture_output=True, text=True, timeout=30)


def main():
    source = (ROOT / "prepare.py").read_text()
    for name, anchor, _, _ in CASES:
        if source.count(anchor) != 1:
            raise SystemExit("nonunique overlay mutation anchor: " + name)
    for name, anchor, replacement, test in CASES:
        with tempfile.TemporaryDirectory(prefix="mimas-overlay-mutation-") as directory:
            target = Path(directory)
            (target / "xray-selective").mkdir()
            shutil.copyfile(ROOT.parent / "test_xray_overlay.py", target / "test_xray_overlay.py")
            path = target / "xray-selective/prepare.py"
            path.write_text(source)
            baseline = run(target, test)
            if baseline.returncode:
                raise SystemExit("baseline failed: " + name + "\n" + baseline.stdout + baseline.stderr)
            path.write_text(source.replace(anchor, replacement))
            mutated = run(target, test)
            output = mutated.stdout + mutated.stderr
            if mutated.returncode == 0 or "FAIL:" not in output or "ERROR:" in output:
                raise SystemExit("SURVIVED or invalid: " + name + "\n" + output)
            print("CAUGHT " + name, flush=True)


if __name__ == "__main__":
    main()
