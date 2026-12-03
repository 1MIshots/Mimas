"""Check the actual libc selected by MVS/replacements against SQLite's pin."""
import json
import os
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[2]


def module(name):
    data = json.loads(subprocess.check_output([os.environ.get("GO_BIN", "go"), "list", "-m", "-json", name], cwd=ROOT, text=True))
    return data.get("Replace", data)


def check(sqlite, libc):
    source = Path(sqlite["GoMod"]).read_text(encoding="utf-8")
    match = re.search(r"\bmodernc\.org/libc\s+(v[^\s)]+)", source)
    if not match or libc.get("Version") != match[1]:
        raise ValueError("SQLite and its generated libc bindings do not use the same pinned version")
    return match[1]


def main():
    sqlite, libc = module("modernc.org/sqlite"), module("modernc.org/libc")
    version = check(sqlite, libc)
    print("SQLite " + sqlite["Version"] + "; effective libc " + version + "; pins match")


if __name__ == "__main__":
    main()
