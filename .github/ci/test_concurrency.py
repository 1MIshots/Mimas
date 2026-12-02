"""Which runs of ci.yml share a concurrency group (and so can cancel or
replace each other), computed from the workflow's own expressions.

Run: python3 -m unittest discover -s .github/ci -p 'test_*.py'

GitHub keeps at most one running and one pending run per group: a new
pending run replaces the pending one whatever cancel-in-progress says, and
cancel-in-progress also cancels the running one. So runs that must finish
(tags, manual runs) need a group of their own.
"""

import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import expr  # noqa: E402

WORKFLOW = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "workflows", "ci.yml")


def concurrency():
    with open(WORKFLOW, encoding="utf-8") as f:
        text = f.read()
    m = re.search(r"\nconcurrency:\n  group: (.*)\n  cancel-in-progress: (.*)\n", text)
    return m.group(1), m.group(2)


def github(event, ref, run_id, pr=None):
    ctx = {"event_name": event, "ref": ref, "run_id": run_id, "run_attempt": 1, "event": {}}
    if pr is not None:
        ctx["event"] = {"pull_request": {"number": pr}}
    return {"github": ctx}


def run(event, ref, run_id, pr=None):
    group, cancel = concurrency()
    ctx = github(event, ref, run_id, pr)
    return expr.interpolate(group, ctx), expr.truthy(expr.evaluate(cancel.strip()[3:-2], ctx))


class Evaluator(unittest.TestCase):
    def test_operators_follow_github(self):
        ctx = {"a": {"b": "X"}, "n": 0}
        self.assertEqual(expr.evaluate("a.b == 'x'", ctx), True)  # case-insensitive
        self.assertEqual(expr.evaluate("n && 'y' || 'z'", ctx), "z")
        self.assertEqual(expr.evaluate("a.b && 'y' || 'z'", ctx), "y")
        self.assertEqual(expr.evaluate("a.missing.deeper", ctx), None)
        self.assertEqual(expr.evaluate("format('{0}-{1}', a.b, 7)", ctx), "X-7")
        self.assertEqual(expr.evaluate("!(a.b == 'x') || startsWith('refs/tags/v1', 'refs/tags/')", ctx), True)
        self.assertEqual(expr.interpolate("ci-${{ format('{0}', 'it''s') }}", ctx), "ci-it's")


class Groups(unittest.TestCase):
    def test_three_manual_runs_of_one_branch_never_share_a_group(self):
        runs = [run("workflow_dispatch", "refs/heads/feature", rid) for rid in (101, 102, 103)]
        self.assertEqual(len({g for g, _ in runs}), 3, runs)
        self.assertTrue(all(not c for _, c in runs), runs)

    def test_a_tag_pushed_again_gets_its_own_run(self):
        runs = [run("push", "refs/tags/v0.1.0", rid) for rid in (201, 202)] + [run("push", "refs/tags/v0.2.0", 203)]
        self.assertEqual(len({g for g, _ in runs}), 3, runs)
        self.assertTrue(all(not c for _, c in runs), runs)

    def test_commits_of_one_pull_request_share_a_group_and_cancel(self):
        a, b = run("pull_request", "refs/pull/7/merge", 301, pr=7), run("pull_request", "refs/pull/7/merge", 302, pr=7)
        self.assertEqual(a[0], b[0])
        self.assertTrue(a[1] and b[1])
        self.assertNotEqual(a[0], run("pull_request", "refs/pull/8/merge", 303, pr=8)[0])

    def test_commits_of_main_share_a_group_and_cancel(self):
        a, b = run("push", "refs/heads/main", 401), run("push", "refs/heads/main", 402)
        self.assertEqual(a[0], b[0])
        self.assertTrue(a[1] and b[1])

    def test_no_run_that_must_finish_shares_a_group_with_one_that_cancels(self):
        cancelling = {run("pull_request", "refs/pull/7/merge", 1, pr=7)[0], run("push", "refs/heads/main", 2)[0]}
        finishing = {run("workflow_dispatch", "refs/heads/main", 3)[0], run("workflow_dispatch", "refs/pull/7/merge", 4)[0],
                     run("push", "refs/tags/v1", 5)[0]}
        self.assertFalse(cancelling & finishing)


if __name__ == "__main__":
    unittest.main()
