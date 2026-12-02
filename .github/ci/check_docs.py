"""Checks for documentation changes.

    python3 .github/ci/check_docs.py --all
    python3 .github/ci/check_docs.py --base SHA --head SHA

Relative links in Markdown files must point to an existing file or
directory, and a `#fragment` into a Markdown file to an existing heading
(GitHub's anchor rules). Changed text files must not keep merge conflict
markers. `--all` checks every tracked Markdown file (a full CI run); with a
base and head only the Markdown files the change adds or edits, and every
changed file for conflict markers. Standard library only; tests in
test_check_docs.py.
"""

import argparse
import os
import re
import subprocess
import sys
from urllib.parse import unquote

LINK = re.compile(r"!?\[(?:[^\]\\]|\\.)*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
FENCE = re.compile(r"^\s{0,3}(```|~~~)")
HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$")
HTML_ID = re.compile(r"<a\s+(?:name|id)=\"([^\"]+)\"", re.I)
SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*:")
MARKERS = ("<<<<<<< ", ">>>>>>> ")


def prose_lines(text):
    """(line number, line) outside fenced code, with inline code removed."""
    fence = None
    for number, line in enumerate(text.splitlines(), 1):
        m = FENCE.match(line)
        if m:
            if fence is None:
                fence = m.group(1)
            elif m.group(1) == fence:
                fence = None
            continue
        if fence is None:
            yield number, re.sub(r"`+[^`]*`+", "", line)


def slug(heading):
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", heading)  # links keep their text
    text = text.replace("`", "").lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def anchors(text):
    seen, out = {}, set()
    fence = None
    for line in text.splitlines():
        m = FENCE.match(line)
        if m:
            fence = m.group(1) if fence is None else (None if m.group(1) == fence else fence)
            continue
        if fence is not None:
            continue
        out.update(HTML_ID.findall(line))
        h = HEADING.match(line)
        if h:
            base = slug(h.group(2))
            n = seen.get(base, 0)
            seen[base] = n + 1
            out.add(base if n == 0 else "%s-%d" % (base, n))
    return out


def check_links(root, path):
    """Problems with the relative links of one Markdown file (path relative to root)."""
    full = os.path.join(root, path)
    with open(full, encoding="utf-8") as f:
        text = f.read()
    problems = []
    cache = {}
    for number, line in prose_lines(text):
        for m in LINK.finditer(line):
            target = m.group(1)
            if SCHEME.match(target):
                continue
            file_part, _, fragment = target.partition("#")
            file_part = unquote(file_part)
            if not file_part:
                resolved = full
            elif file_part.startswith("/"):
                resolved = os.path.join(root, file_part.lstrip("/"))
            else:
                resolved = os.path.normpath(os.path.join(os.path.dirname(full), file_part))
            where = "%s:%d: %s" % (path, number, target)
            if not os.path.exists(resolved):
                problems.append(where + " (no such file)")
                continue
            if fragment and resolved.endswith(".md") and os.path.isfile(resolved):
                if resolved not in cache:
                    with open(resolved, encoding="utf-8") as f:
                        cache[resolved] = anchors(f.read())
                if unquote(fragment).lower() not in cache[resolved]:
                    problems.append(where + " (no such heading)")
    return problems


def check_markers(root, path):
    full = os.path.join(root, path)
    try:
        with open(full, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except (UnicodeDecodeError, IsADirectoryError):
        return []
    return ["%s:%d: merge conflict marker" % (path, i) for i, line in enumerate(lines, 1) if line.startswith(MARKERS)]


def changed(root, base, head):
    out = subprocess.run(["git", "diff", "-z", "--name-only", "--diff-filter=ACMRT", base + "..." + head],
                         cwd=root, check=True, capture_output=True).stdout.decode("utf-8")
    return [p for p in out.split("\0") if p]


def tracked_markdown(root):
    out = subprocess.run(["git", "ls-files", "-z", "*.md"], cwd=root, check=True, capture_output=True).stdout
    return [p for p in out.decode("utf-8").split("\0") if p]


def main(argv):
    p = argparse.ArgumentParser()
    p.add_argument("--all", action="store_true")
    p.add_argument("--base", default="")
    p.add_argument("--head", default="")
    p.add_argument("--root", default=".")
    a = p.parse_args(argv)
    if a.all:
        markdown, others = tracked_markdown(a.root), []
    elif a.base and a.head:
        files = changed(a.root, a.base, a.head)
        markdown = [f for f in files if f.endswith(".md")]
        others = [f for f in files if not f.endswith(".md")]
    else:
        p.error("--all or --base and --head")
    problems = []
    for path in markdown:
        problems += check_links(a.root, path) + check_markers(a.root, path)
    for path in others:
        problems += check_markers(a.root, path)
    for line in problems:
        print(line)
    print("documents: %d Markdown files checked, %d problems" % (len(markdown), len(problems)))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
