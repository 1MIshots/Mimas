"""Prepare the fixed input set for disposable, unmodified CI baselines.

This helper only copies files. Importing or calling it never changes source or
runs a test, Go command, network request, or mutation case.
"""

from pathlib import Path
import shutil

ROOT = Path(__file__).resolve().parents[2]
PARTS = (".github", "agent", "docs", "panel", "web", "CHANGELOG.md",
         "README.md", "CLAUDE.md", "go.mod")


def prepare_fixture(target, root=ROOT):
    """Copy the allowlisted inputs, including the actual module version source.

    Callers own a fresh temporary target and its cleanup. Missing inputs are
    errors, not silently skipped or replaced with synthetic version strings.
    """
    target, root = Path(target), Path(root)
    for part in PARTS:
        src, dst = root / part, target / part
        if src.is_dir():
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns("node_modules"))
        else:
            shutil.copyfile(src, dst)
