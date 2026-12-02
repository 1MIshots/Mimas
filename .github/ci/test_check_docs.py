"""Documentation checks (.github/ci/check_docs.py).

Run: python3 -m unittest discover -s .github/ci -p 'test_*.py'
"""

import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check_docs  # noqa: E402

REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))


class Tree(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.write("docs/plan.md", "# План A2\n\n## Порядок работ\n\n## Порядок работ\n\n### `R12`: журнал агента\n"
                                   "\n<a id=\"custom\"></a>\n")
        self.write("panel/README.md", "# Panel\n")
        os.makedirs(os.path.join(self.root, "docs/adr"))

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, path, text):
        full = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)

    def problems(self, text):
        self.write("docs/x.md", text)
        return check_docs.check_links(self.root, "docs/x.md")

    def test_good_links(self):
        text = ("[plan](plan.md) [dir](adr/) [up](../panel/README.md) [root](/panel/README.md)\n"
                "[a](plan.md#план-a2) [b](plan.md#порядок-работ) [c](plan.md#порядок-работ-1) "
                "[d](plan.md#r12-журнал-агента) [e](plan.md#custom) [self](#top)\n# Top\n"
                "[web](https://example.com/x) [mail](mailto:a@example.com) ![img](plan.md \"title\")\n")
        self.assertEqual(self.problems(text), [])

    def test_a_missing_file(self):
        p = self.problems("text [gone](missing.md) more\n")
        self.assertEqual(len(p), 1)
        self.assertIn("docs/x.md:1: missing.md (no such file)", p[0])

    def test_a_missing_heading(self):
        p = self.problems("[x](plan.md#нет-такого)\n[y](#nowhere)\n")
        self.assertEqual(len(p), 2)
        self.assertTrue(all("no such heading" in s for s in p))

    def test_a_third_duplicate_heading_does_not_exist(self):
        self.assertEqual(len(self.problems("[x](plan.md#порядок-работ-2)\n")), 1)

    def test_code_is_not_checked(self):
        text = "`[a](missing.md)`\n```\n[b](missing.md)\n```\n~~~md\n[c](missing.md)\n~~~\n"
        self.assertEqual(self.problems(text), [])

    def test_conflict_markers(self):
        self.write("panel/a.go", "package a\n<<<<<<< HEAD\nx\n=======\ny\n>>>>>>> other\n")
        self.assertEqual(len(check_docs.check_markers(self.root, "panel/a.go")), 2)
        self.write("docs/setext.md", "Title\n=======\n")
        self.assertEqual(check_docs.check_markers(self.root, "docs/setext.md"), [])


class Changed(unittest.TestCase):
    def git(self, *args):
        return subprocess.run(["git", "-C", self.root, *args], check=True, capture_output=True, text=True).stdout

    def test_only_added_or_edited_files_and_a_red_exit(self):
        with tempfile.TemporaryDirectory() as self.root:
            self.git("init", "-q", "-b", "main")
            self.git("config", "user.email", "ci@example.invalid")
            self.git("config", "user.name", "ci")
            for name, text in (("a.md", "# A\n"), ("b.md", "# B\n"), ("gone.md", "# G\n")):
                with open(os.path.join(self.root, name), "w", newline="\n") as f:
                    f.write(text)
            self.git("add", "-A")
            self.git("commit", "-q", "-m", "base")
            base = self.git("rev-parse", "HEAD").strip()
            with open(os.path.join(self.root, "a.md"), "a", newline="\n") as f:
                f.write("[broken](gone.md)\n")
            self.git("rm", "-q", "gone.md")
            self.git("commit", "-qam", "head")
            self.assertEqual(check_docs.changed(self.root, base, "HEAD"), ["a.md"])
            self.assertEqual(check_docs.main(["--root", self.root, "--base", base, "--head", "HEAD"]), 1)


class Repository(unittest.TestCase):
    def test_the_repository_links_are_really_checked(self):
        # The plan of A1 links to its own sections; a broken copy must fail.
        problems = check_docs.check_links(REPO, "docs/PROJECT_STATE.md")
        self.assertEqual(problems, [])
        with open(os.path.join(REPO, "docs/PROJECT_STATE.md"), encoding="utf-8") as f:
            text = f.read()
        self.assertIn("](", text)


if __name__ == "__main__":
    unittest.main()
