"""ci-result never reports a false success (.github/ci/verdict.py).

Run: python3 -m unittest discover -s .github/ci -p 'test_*.py'
"""

import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import changes  # noqa: E402
import verdict  # noqa: E402

WORKFLOW = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "workflows", "ci.yml")


def needs(plan, results=None, changes_result="success"):
    """A `needs` context as GitHub gives it: every job that ran or was skipped."""
    out = {"changes": {"result": changes_result, "outputs": dict(plan)}}
    for job, key in verdict.JOBS.items():
        out[job] = {"result": "success" if plan.get(key) == "true" else "skipped", "outputs": {}}
    for job, result in (results or {}).items():
        out[job]["result"] = result
    return out


PANEL_ONLY = changes.classify([("M", "panel/internal/usage/store.go")], exists=lambda p: False)
FULL = changes.full_plan("push", exists=lambda p: False)


class Verdict(unittest.TestCase):
    def test_every_needed_job_succeeded(self):
        self.assertEqual(verdict.problems(needs(PANEL_ONLY)), [])
        self.assertEqual(verdict.problems(needs(FULL)), [])

    def test_a_planned_skip_is_fine(self):
        n = needs(PANEL_ONLY)
        self.assertEqual(n["xray-selective"]["result"], "skipped")
        self.assertEqual(verdict.problems(n), [])

    def test_a_failed_cancelled_or_skipped_needed_job_is_red(self):
        for result in ("failure", "cancelled", "skipped", "", None):
            p = verdict.problems(needs(PANEL_ONLY, {"panel": result}))
            self.assertTrue(p, result)

    def test_a_job_that_ran_without_being_planned_is_red(self):
        # Its `if` and the plan disagree: something is wrong with the workflow.
        for result in ("success", "failure", "cancelled"):
            self.assertTrue(verdict.problems(needs(PANEL_ONLY, {"nginx": result})), result)

    def test_changes_must_succeed(self):
        for result in ("failure", "cancelled", "skipped"):
            n = needs(PANEL_ONLY, changes_result=result)
            self.assertTrue(verdict.problems(n), result)
        # Outputs of a failed changes job are empty, so every job looks unplanned.
        n = needs(PANEL_ONLY, changes_result="failure")
        n["changes"]["outputs"] = {}
        for job in verdict.JOBS:
            n[job]["result"] = "skipped"
        self.assertTrue(verdict.problems(n))

    def test_missing_or_odd_outputs_are_red(self):
        for key in changes.JOB_KEYS + ("full", "mutations"):
            plan = dict(PANEL_ONLY)
            del plan[key]
            self.assertTrue(verdict.problems(needs(plan)), key)
            plan = dict(PANEL_ONLY)
            plan[key] = "maybe"
            self.assertTrue(verdict.problems(needs(plan)), key)

    def test_a_full_plan_must_run_every_mutation(self):
        plan = dict(FULL)
        plan["mutations"] = "changed"
        self.assertTrue(verdict.problems(needs(plan)))

    def test_every_job_must_be_reported(self):
        n = needs(PANEL_ONLY)
        del n["docs"]
        self.assertTrue(verdict.problems(n))
        n = needs(PANEL_ONLY)
        n["surprise"] = {"result": "success", "outputs": {}}
        self.assertTrue(verdict.problems(n))

    def test_two_jobs_cover_one_key_for_go(self):
        # lint and go are separate jobs with separate keys.
        self.assertEqual(verdict.JOBS["lint"], "lint")
        self.assertEqual(verdict.JOBS["go"], "go")


class Workflow(unittest.TestCase):
    """The workflow file and the verdict agree on the jobs."""

    def setUp(self):
        with open(WORKFLOW, encoding="utf-8") as f:
            self.text = f.read()
        body = self.text.split("\njobs:\n", 1)[1]
        self.jobs = {}
        for m in re.finditer(r"^  ([a-z0-9-]+):\n(.*?)(?=^  [a-z0-9-]+:\n|\Z)", body, re.M | re.S):
            self.jobs[m.group(1)] = m.group(2)

    def test_the_same_jobs(self):
        self.assertEqual(set(self.jobs), set(verdict.JOBS) | {"changes", "ci-result"})

    def test_every_job_runs_only_by_its_own_plan_key(self):
        for job, key in verdict.JOBS.items():
            block = self.jobs[job]
            self.assertIn("needs: changes\n", block, job)
            self.assertRegex(block, r"\n    if: needs\.changes\.outputs\.%s == 'true'\n" % re.escape(key), job)

    def test_ci_result_always_runs_after_every_job(self):
        block = self.jobs["ci-result"]
        self.assertIn("    if: always()\n", block)
        m = re.search(r"needs: \[([^\]]*)\]", block)
        self.assertEqual({s.strip() for s in m.group(1).split(",")}, set(verdict.JOBS) | {"changes"})
        self.assertIn("toJSON(needs)", block)

    def test_changes_exports_every_key(self):
        block = self.jobs["changes"]
        for key in changes.JOB_KEYS + ("full", "mutations", "go_packages", "reason"):
            self.assertIn("      %s: ${{ steps.plan.outputs.%s }}\n" % (key, key), block, key)
        self.assertNotRegex(block, r"\n    if:")

    def test_stale_runs_are_cancelled_but_release_and_manual_runs_finish(self):
        m = re.search(r"\nconcurrency:\n  group: (.*)\n  cancel-in-progress: (.*)\n", self.text)
        self.assertIsNotNone(m)
        self.assertIn("github.event.pull_request.number", m.group(1))
        cancel = m.group(2)
        self.assertIn("github.event_name == 'pull_request'", cancel)
        self.assertIn("github.ref == 'refs/heads/main'", cancel)
        self.assertNotIn("tags", cancel)
        self.assertNotIn("workflow_dispatch", cancel)


if __name__ == "__main__":
    unittest.main()
