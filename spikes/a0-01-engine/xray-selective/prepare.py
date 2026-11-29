"""Apply the experimental overlay to an isolated pinned Xray source checkout."""

import argparse
import hashlib
import os
from pathlib import Path
import subprocess

UPSTREAM = "a4a3dff5b20c2faae567b742c172c7b95e75c083"


def check_pristine_build_tree(source, expected_pin):
    source = Path(source).resolve()
    if git(source, "rev-parse", "HEAD").decode().strip() != expected_pin:
        raise ValueError("wrong upstream commit for the stock baseline")
    if git(source, "diff", "--binary") or git(source, "diff", "--cached", "--binary"):
        raise ValueError("stock baseline requires an unmodified checkout")
    if git(source, "ls-files", "--others", "-z"):
        raise ValueError("stock baseline refuses untracked files, including ignored source")
    for entry in git(source, "ls-files", "-s", "-z").split(b"\0"):
        if not entry:
            continue
        metadata, name = entry.split(b"\t", 1)
        mode, expected, stage = metadata.split()
        path = source / os.fsdecode(name)
        if mode == b"120000":
            data = os.fsencode(os.readlink(path))
        elif mode in (b"100644", b"100755") and stage == b"0":
            data = path.read_bytes()
        else:
            raise ValueError("unsupported source index entry")
        blob = b"blob " + str(len(data)).encode() + b"\0" + data
        if hashlib.sha1(blob, usedforsecurity=False).hexdigest().encode() != expected:
            raise ValueError("source bytes differ from Git; use a fresh canonical LF checkout")


def git(source, *args, input_data=None):
    return subprocess.run(["git", "-c", "core.autocrlf=input", "-C", str(source), *args],
                          check=True, capture_output=True, input=input_data, timeout=30).stdout


def apply_overlay(source, expected_pin, patch_path, overlay_root):
    source = Path(source).resolve()
    if git(source, "rev-parse", "HEAD").decode().strip() != expected_pin:
        raise ValueError("Xray source is not at the reviewed upstream commit")
    patch = Path(patch_path).read_bytes().replace(b"\r\n", b"\n")
    if git(source, "diff", "--cached", "--binary"):
        raise ValueError("staged owner edits must be preserved")
    current = git(source, "diff", "--binary")
    if current and current != patch:
        raise ValueError("unrelated tracked edits must be preserved")
    writes = []
    for template in sorted(Path(overlay_root).rglob("*.go.txt")):
        target = source / template.relative_to(overlay_root).with_suffix("")
        if not target.resolve().is_relative_to(source):
            raise ValueError("overlay destination escapes the isolated checkout")
        contents = template.read_text(encoding="utf-8")
        if target.exists() and target.read_text(encoding="utf-8") != contents:
            raise ValueError("conflicting untracked overlay must be preserved")
        writes.append((target, contents))
    if not writes:
        raise ValueError("overlay templates missing")
    if not current:
        git(source, "apply", "--check", "-", input_data=patch)
        git(source, "apply", "-", input_data=patch)
    for target, contents in writes:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("w", encoding="utf-8", newline="\n") as output:
            output.write(contents)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--check-pristine", action="store_true")
    args = parser.parse_args()
    directory = Path(__file__).resolve().parent
    try:
        if args.check_pristine:
            check_pristine_build_tree(args.source, UPSTREAM)
        else:
            apply_overlay(args.source, UPSTREAM, directory / "xray.patch", directory / "overlay")
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        parser.exit(1, f"overlay refused: {error}\n")
    print("Canonical pinned checkout verified" if args.check_pristine else "Pinned Xray overlay ready; application go.mod unchanged")


if __name__ == "__main__":
    main()
