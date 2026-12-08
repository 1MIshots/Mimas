#!/usr/bin/env python3
"""Build a baseline and three WAL durability mutants before using sudo."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile


def build(root, output, kind, overlay=None):
    cmd = ["go", "test", "-c", "-o", str(output / kind)]
    if overlay:
        cmd.extend(["-overlay", str(overlay)])
    cmd.append("./agent/powerloss")
    env = dict(os.environ, GOOS="linux", GOARCH="amd64", CGO_ENABLED="0")
    subprocess.run(cmd, check=True, cwd=root, env=env)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="new directory for the four test binaries")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    output = args.output.resolve()
    output.mkdir(mode=0o700)
    build(root, output, "stock")
    with tempfile.TemporaryDirectory(prefix="mimas-r12-overlays-") as tmp:
        overlay, modified = Path(tmp) / "overlay.json", Path(tmp) / "db.go"
        for kind in ("journal", "accounting", "lease"):
            source = root / "agent" / kind / "db.go"
            original = source.read_text(encoding="utf-8")
            mutant = original
            # Lower the setting and allow exactly that setting. If the
            # runtime guard refused to open, it would not test power loss.
            for old, new in (("synchronous(FULL)", "synchronous(NORMAL)"), ('"synchronous": 2', '"synchronous": 1')):
                if mutant.count(old) != 1:
                    raise RuntimeError(f"{kind}: a unique mutation anchor is required for {old}")
                mutant = mutant.replace(old, new)
            modified.write_text(mutant, encoding="utf-8")
            overlay.write_text(json.dumps({"Replace": {str(source): str(modified)}}), encoding="utf-8")
            build(root, output, kind, overlay)
    print(f"Built baseline and three WAL NORMAL mutants in {output}")


if __name__ == "__main__":
    main()
