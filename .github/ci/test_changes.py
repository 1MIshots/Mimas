"""Scenarios of the change classifier (.github/ci/changes.py).

Run: python3 -m unittest discover -s .github/ci -p 'test_*.py'
"""

import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import changes  # noqa: E402

WEB = {"web/package.json"}  # a tree that has a UI project


def run(entries, tree=frozenset()):
    return changes.classify(entries, exists=lambda p: p in tree)


def flags(plan):
    return {k for k in changes.JOB_KEYS if plan[k] == "true"}


class Scenarios(unittest.TestCase):
    def test_agent_has_its_own_go_package_scope(self):
        plan = run([("M", "agent/journal/commands.go"), ("A", "agent/journal/crash_test.go")])
        self.assertEqual(flags(plan), {"lint", "go"})
        self.assertEqual(plan["go_packages"], "./agent/...")
        self.assertEqual(plan["full"], "false")

    def test_only_documents(self):
        plan = run([("M", "docs/plan/a2-foundation.md"), ("A", "panel/NEW-REPORT.md"), ("M", "CLAUDE.md")])
        self.assertEqual(flags(plan), {"docs"})
        self.assertEqual(plan["full"], "false")

    def test_only_the_panel(self):
        plan = run([("M", "panel/internal/usage/store.go"), ("A", "panel/internal/usage/replay_review_test.go")])
        self.assertEqual(flags(plan), {"lint", "panel"})
        self.assertEqual(plan["mutations"], "changed")
        self.assertEqual(plan["go_packages"], "")

    def test_panel_with_its_report_also_checks_documents(self):
        plan = run([("M", "panel/internal/usage/store.go"), ("M", "panel/READ-API-REPORT.md")])
        self.assertEqual(flags(plan), {"docs", "lint", "panel"})

    def test_shared_go_module_files_run_everything(self):
        for path in ("go.mod", "go.sum"):
            plan = run([("M", path)], WEB)
            self.assertEqual(plan["full"], "true", path)
            self.assertEqual(plan["reason"], "shared file " + path)  # a rule of its own, not "unknown"
            self.assertEqual(flags(plan), set(changes.JOB_KEYS), path)
            self.assertEqual(plan["mutations"], "all")
            self.assertEqual(plan["go_packages"], "./...")

    def test_migrations_run_every_panel_mutation(self):
        plan = run([("A", "panel/migrations/00013_keys.sql")])
        self.assertEqual(flags(plan), {"lint", "panel"})
        self.assertEqual(plan["mutations"], "all")

    def test_shared_test_tools_run_every_panel_mutation(self):
        for path in ("panel/internal/dbtest/dbtest.go", "panel/internal/testagent/agent.go"):
            plan = run([("M", path)])
            self.assertTrue({"panel"} <= flags(plan), path)
            self.assertEqual(plan["mutations"], "all", path)

    def test_the_mutation_list_is_left_to_the_selection(self):
        # A new case only runs that case; a change to the runner itself runs
        # all of them (decided by panel/mutation_select.py, which compares
        # the file with the base version).
        plan = run([("M", "panel/mutation_check.py")])
        self.assertEqual(flags(plan), {"panel"})
        self.assertEqual(plan["mutations"], "changed")

    def test_workflows_and_ci_scripts_run_everything(self):
        for path in (".github/workflows/ci.yml", ".github/ci/changes.py", ".github/workflows/new.yml", ".gitattributes",
                     "panel/mutation_select.py", "panel/test_mutation_select.py"):
            plan = run([("M", path)])
            self.assertEqual(plan["full"], "true", path)
            self.assertEqual(plan["reason"], "shared file " + path)
            self.assertEqual(plan["mutations"], "all", path)

    def test_an_unknown_path_runs_everything(self):
        for path in ("Makefile", "tools/gen.go", "package.json", "bin/helper"):
            plan = run([("A", path)])
            self.assertEqual(plan["full"], "true", path)
            self.assertIn(path, plan["reason"])

    def test_an_empty_or_unreadable_change_set_runs_everything(self):
        self.assertEqual(run([])["full"], "true")
        self.assertEqual(run([("X", "panel/internal/usage/store.go")])["full"], "true")

    def test_the_ui_runs_for_its_files_its_api_contracts_and_build_config(self):
        for path in ("web/src/App.tsx", "web/package.json", "web/package-lock.json", "web/vite.config.ts",
                     "web/.node-version", "panel/internal/api/router.go", "panel/internal/httpapi/errors.go",
                     "panel/internal/auth/session.go", "panel/internal/config/config.go",
                     "panel/internal/server/server.go", "panel/internal/page/page.go"):
            self.assertIn("ui", flags(run([("M", path)], WEB)), path)

    def test_the_package_that_embeds_the_ui_runs_the_ui(self):
        # ADR-0022 п. 8: the Go package with the embedded files is a UI contract.
        for path in ("panel/internal/webui/webui.go", "panel/internal/webui/real.go"):
            self.assertIn("ui", flags(run([("M", path)], WEB)), path)

    def test_ui_files_also_rebuild_the_panel_that_embeds_them(self):
        self.assertEqual(flags(run([("M", "web/src/App.tsx")], WEB)), {"ui", "lint", "panel"})

    def test_without_a_ui_project_there_is_no_ui_job(self):
        self.assertNotIn("ui", flags(run([("M", "panel/internal/api/router.go")])))
        self.assertNotIn("ui", flags(run([("M", "go.mod")])))

    def test_a_panel_change_away_from_the_api_does_not_run_the_ui(self):
        self.assertNotIn("ui", flags(run([("M", "panel/internal/usage/store.go")], WEB)))

    def test_spikes_run_their_own_checks(self):
        cases = {
            "spikes/a0-01-engine/sim.py": {"lint", "go", "xray", "shell"},
            "spikes/a0-02-channel/channel.go": {"lint", "go", "nginx", "channel"},
            "spikes/a0-06-journal/journal.go": {"lint", "go", "journal"},
            "spikes/a0-06-restore/restore_test.go": {"lint", "go", "restore"},
            "spikes/a0-05-compiler/compile.go": {"lint", "go"},
        }
        for path, want in cases.items():
            plan = run([("M", path)])
            self.assertEqual(flags(plan), want, path)
            self.assertEqual(plan["go_packages"], "./" + "/".join(path.split("/")[:2]) + "/...", path)

    def test_the_installer(self):
        plan = run([("M", "installer/mimas-node-install.sh"), ("M", "installer/net_test.go")])
        self.assertEqual(flags(plan), {"lint", "go", "shell"})
        self.assertEqual(plan["go_packages"], "./installer/...")

    def test_a_shell_script_anywhere_runs_shell_checks(self):
        self.assertIn("shell", flags(run([("M", "panel/internal/auth/survivors.sh")])))

    def test_a_rename_counts_both_paths(self):
        # A document turned into code, and code moved out of the panel.
        plan = run([("R087", "docs/notes.md", "panel/internal/usage/notes.go")])
        self.assertEqual(flags(plan), {"docs", "lint", "panel"})
        plan = run([("R100", "panel/internal/usage/old.go", "spikes/a0-05-compiler/old.go")])
        self.assertEqual(flags(plan), {"lint", "panel", "go"})
        self.assertEqual(plan["go_packages"], "./spikes/a0-05-compiler/...")

    def test_a_deletion_is_still_checked(self):
        plan = run([("D", "panel/internal/usage/replay_review_test.go")])
        self.assertEqual(flags(plan), {"lint", "panel"})
        self.assertEqual(run([("D", "go.sum")])["full"], "true")
        self.assertEqual(run([("D", ".github/workflows/ci.yml")])["full"], "true")

    def test_several_go_trees_are_listed_once_each(self):
        plan = run([("M", "installer/a.go"), ("M", "installer/b.go"), ("M", "spikes/a0-03-client/c.go")])
        self.assertEqual(plan["go_packages"], "./installer/... ./spikes/a0-03-client/...")

    def test_every_job_key_is_always_present(self):
        for entries in ([], [("M", "README.md")], [("M", "go.mod")]):
            plan = run(entries)
            for key in changes.JOB_KEYS + ("full", "mutations", "go_packages", "reason"):
                self.assertIn(key, plan)
            for key in changes.JOB_KEYS + ("full",):
                self.assertIn(plan[key], ("true", "false"))


class Events(unittest.TestCase):
    def test_full_events(self):
        for event, ref in (("push", "refs/heads/main"), ("push", "refs/tags/v0.1.0"), ("workflow_dispatch", "refs/heads/x"),
                           ("schedule", "refs/heads/main")):
            # Even with commits given, another event never narrows the run.
            plan = changes.plan_for_event(event, ref, "HEAD~1", "HEAD", exists=lambda p: False)
            self.assertEqual(plan["full"], "true", event)
            self.assertEqual(plan["reason"], "%s on %s" % (event, ref))
            self.assertEqual(plan["mutations"], "all")

    def test_a_pull_request_without_shas_runs_everything(self):
        plan = changes.plan_for_event("pull_request", "refs/pull/1/merge", "", "", exists=lambda p: False)
        self.assertEqual(plan["full"], "true")


class GitDiff(unittest.TestCase):
    """The real `git diff -z` output, with a rename, a deletion and an odd name."""

    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True, text=True).stdout

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = self.tmp.name
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "ci@example.invalid")
        self.git("config", "user.name", "ci")
        self.write("panel/internal/usage/store.go", "package usage\n" + "// line\n" * 40)
        self.write("docs/gone.md", "# gone\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
        self.base = self.git("rev-parse", "HEAD").strip()

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, path, text):
        full = os.path.join(self.repo, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)

    def test_rename_deletion_and_spaces(self):
        os.makedirs(os.path.join(self.repo, "spikes/a0-05-compiler"))
        self.git("mv", "panel/internal/usage/store.go", "spikes/a0-05-compiler/store.go")
        self.git("rm", "-q", "docs/gone.md")
        self.write("docs/with space.md", "# x\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "head")
        entries = changes.git_changes(self.base, "HEAD", cwd=self.repo)
        self.assertIn(("D", "docs/gone.md"), entries)
        self.assertIn(("A", "docs/with space.md"), entries)
        renames = [e for e in entries if e[0].startswith("R")]
        self.assertEqual(renames, [(renames[0][0], "panel/internal/usage/store.go", "spikes/a0-05-compiler/store.go")])
        plan = changes.classify(entries, exists=lambda p: False)
        self.assertEqual(flags(plan), {"docs", "lint", "panel", "go"})

    def test_an_unknown_base_fails_loudly(self):
        with self.assertRaises(subprocess.CalledProcessError):
            changes.git_changes("0" * 40, "HEAD", cwd=self.repo)


if __name__ == "__main__":
    unittest.main()
