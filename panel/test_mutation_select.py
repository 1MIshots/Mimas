"""Which panel mutations a change runs (panel/mutation_select.py).

Run: python3 -m unittest discover -s panel -p 'test_mutation_select.py'
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mutation_select as ms  # noqa: E402

USAGE, CONTROL, AUDIT, E2E = "panel/internal/usage", "panel/internal/control", "panel/internal/audit", "panel/e2e"
CASES = [
    ("fresh", USAGE, "store.go", "a", "b", "TestFresh"),
    ("over the endpoint", CONTROL, "../usage/store.go", "a", "b", "TestEndpoint"),
    ("audit order", AUDIT, "audit.go", "c", "d", "TestAudit"),
    ("serve expires", E2E, "../cmd/mimas-panel/main.go", "e", "f", "TestA1"),
]
# Package -> (files, dirs) of its module dependencies, as go list would give.
DEPS = {
    USAGE: ({"panel/internal/usage/store.go", "panel/internal/usage/store_test.go", "panel/internal/db/db.go"},
            {"panel/internal/usage", "panel/internal/db"}),
    CONTROL: ({"panel/internal/control/usage.go", "panel/internal/usage/store.go", "panel/internal/db/db.go"},
              {"panel/internal/control", "panel/internal/usage", "panel/internal/db"}),
    AUDIT: ({"panel/internal/audit/audit.go", "panel/internal/db/db.go"}, {"panel/internal/audit", "panel/internal/db"}),
    E2E: ({"panel/e2e/a1_test.go"}, {"panel/e2e"}),
    "panel/cmd/mimas-panel": ({"panel/cmd/mimas-panel/main.go", "panel/internal/audit/audit.go"},
                              {"panel/cmd/mimas-panel", "panel/internal/audit"}),
}


def deps(package):
    return DEPS[package]


def pick(paths, base_cases=None, runner_changed=False):
    names, _ = ms.select(CASES, paths, deps, CASES if base_cases is None else base_cases, runner_changed)
    return None if names is None else sorted(names)


class Select(unittest.TestCase):
    def test_the_implementation_file(self):
        self.assertEqual(pick(["panel/internal/usage/store.go"]), ["fresh", "over the endpoint"])

    def test_a_changed_test_runs_the_cases_it_guards(self):
        self.assertEqual(pick(["panel/internal/usage/store_test.go"]), ["fresh"])

    def test_a_new_test_file_in_the_package(self):
        # Not in the dependency list of the base, but in the package directory.
        self.assertEqual(pick(["panel/internal/audit/new_review_test.go"]), ["audit order"])

    def test_a_dependency_package(self):
        self.assertEqual(pick(["panel/internal/db/db.go"]), ["audit order", "fresh", "over the endpoint"])

    def test_a_deleted_file_of_a_dependency(self):
        self.assertEqual(pick(["panel/internal/db/gone.go"]),
                         ["audit order", "fresh", "over the endpoint"])

    def test_a_test_file_of_another_package_is_not_built_in(self):
        self.assertEqual(pick(["panel/internal/db/db_test.go"]), [])
        self.assertEqual(pick(["panel/internal/usage/store_test.go"]), ["fresh"])

    def test_testdata_of_a_dependency(self):
        self.assertEqual(pick(["panel/internal/usage/testdata/batch.json"]), ["fresh", "over the endpoint"])

    def test_the_end_to_end_test_follows_the_program_it_builds(self):
        self.assertIn("serve expires", pick(["panel/internal/audit/audit.go"]))
        self.assertEqual(pick(["panel/cmd/mimas-panel/main.go"]), ["serve expires"])

    def test_an_unrelated_change_runs_nothing(self):
        self.assertEqual(pick(["panel/internal/pki/ca.go", "docs/x.md", "installer/net_test.go"]), [])

    def test_a_deleted_or_renamed_away_file_still_counts(self):
        # Gone from the head, so only its directory ties it to a package.
        self.assertEqual(pick(["panel/internal/audit/old_test.go"]), ["audit order"])

    def test_shared_files_run_everything(self):
        for path in ("go.mod", "go.sum", "panel/migrations/00013_keys.sql", "panel/internal/dbtest/dbtest.go",
                     "panel/internal/testagent/agent.go", "panel/mutation_select.py", "panel/test_mutation_select.py",
                     ".github/workflows/ci.yml"):
            self.assertIsNone(pick([path]), path)

    def test_a_change_to_the_runner_runs_everything(self):
        self.assertIsNone(pick(["panel/mutation_check.py"], runner_changed=True))

    def test_a_new_or_changed_case_runs_alone(self):
        base = [c for c in CASES if c[0] != "audit order"] + [("fresh", USAGE, "store.go", "a", "OLD", "TestFresh")]
        base = [c for c in base if c != CASES[0]]
        self.assertEqual(pick(["panel/mutation_check.py"], base_cases=base), ["audit order", "fresh"])

    def test_without_changes_nothing_runs(self):
        self.assertEqual(pick([]), [])


class Runner(unittest.TestCase):
    SOURCE = '''"""doc"""
import os
A, B = "panel/internal/a", "unused"
CASES = [
    ("one", A, "x.go", "p", "q", "TestX"),  # a comment
]
CACHE = os.getcwd()
def run():
    return 1
'''

    def test_cases_are_read_without_running_the_file(self):
        cases = ms.cases_from_source(self.SOURCE)
        self.assertEqual(cases, [("one", "panel/internal/a", "x.go", "p", "q", "TestX")])

    def test_only_code_outside_the_case_list_is_the_runner(self):
        same = self.SOURCE.replace('"TestX"),  # a comment', '"TestX"),\n    ("two", A, "y.go", "p", "q", "TestY"),')
        self.assertEqual(ms.runner_shape(self.SOURCE), ms.runner_shape(same))
        changed = self.SOURCE.replace("return 1", "return 2")
        self.assertNotEqual(ms.runner_shape(self.SOURCE), ms.runner_shape(changed))
        comment = self.SOURCE.replace("# a comment", "# another")
        self.assertEqual(ms.runner_shape(self.SOURCE), ms.runner_shape(comment))


class GoList(unittest.TestCase):
    def test_files_and_dirs_of_module_packages_only(self):
        root = os.path.abspath("/repo")
        stream = "".join(json.dumps(p) for p in (
            {"ImportPath": "fmt", "Dir": "/usr/lib/go/src/fmt", "GoFiles": ["print.go"], "Standard": True},
            {"ImportPath": "github.com/jackc/pgx/v5", "Dir": os.path.abspath("/home/u/go/pkg/mod/pgx"),
             "GoFiles": ["conn.go"]},
            {"ImportPath": "m/sibling", "Dir": os.path.abspath("/repo-other/x"), "GoFiles": ["x.go"]},
            {"ImportPath": "m/panel/internal/usage", "Dir": os.path.join(root, "panel", "internal", "usage"),
             "GoFiles": ["store.go"], "TestGoFiles": ["store_test.go"], "EmbedFiles": ["q.sql"]},
            {"ImportPath": "m/panel/migrations", "Dir": os.path.join(root, "panel", "migrations"),
             "GoFiles": ["migrations.go"], "EmbedFiles": ["00001_identity.sql"]},
        ))
        files, dirs = ms.parse_go_list(stream, root)
        self.assertEqual(dirs, {"panel/internal/usage", "panel/migrations"})
        self.assertEqual(files, {"panel/internal/usage/store.go", "panel/internal/usage/store_test.go",
                                 "panel/internal/usage/q.sql", "panel/migrations/migrations.go",
                                 "panel/migrations/00001_identity.sql"})


class Git(unittest.TestCase):
    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True, text=True).stdout

    def test_renames_count_both_paths_and_deletions_count(self):
        with tempfile.TemporaryDirectory() as self.repo:
            self.git("init", "-q", "-b", "main")
            self.git("config", "user.email", "ci@example.invalid")
            self.git("config", "user.name", "ci")
            os.makedirs(os.path.join(self.repo, "panel/internal/audit"))
            os.makedirs(os.path.join(self.repo, "panel/internal/usage"))
            for name in ("panel/internal/audit/a_test.go", "panel/internal/audit/b.go"):
                with open(os.path.join(self.repo, name), "w", newline="\n") as f:
                    f.write("package audit\n" + "// x\n" * 30)
            self.git("add", "-A")
            self.git("commit", "-q", "-m", "base")
            base = self.git("rev-parse", "HEAD").strip()
            self.git("mv", "panel/internal/audit/a_test.go", "panel/internal/usage/a_test.go")
            self.git("rm", "-q", "panel/internal/audit/b.go")
            self.git("commit", "-q", "-m", "head")
            paths = ms.changed_paths(self.repo, base)
            self.assertEqual(sorted(paths), ["panel/internal/audit/a_test.go", "panel/internal/audit/b.go",
                                             "panel/internal/usage/a_test.go"])
            with self.assertRaises(subprocess.CalledProcessError):
                ms.changed_paths(self.repo, "0" * 40)


if __name__ == "__main__":
    unittest.main()
