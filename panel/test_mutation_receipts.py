"""Synthetic CI receipt contract tests; no Go, network, or mutations execute."""

import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import mutation_receipts as contract


def identity():
    return {"repository": "owner/repo", "event": "pull_request", "head_sha": "1" * 40,
            "base_sha": "2" * 40, "tested_sha": "3" * 40, "tested_tree_sha": "4" * 40,
            "run_id": 101, "run_attempt": 2}


def fixture(scope="all", full="false", cases=None):
    cases = ["first", "second", "third"] if cases is None else cases
    manifest = {"version": 1, "source_sha256": "a" * 64, "source_count": 3,
                "scope": scope, "cases": cases}
    planner = {"full": full, "panel": "true", "mutations": scope,
               "ui": "false", "go": "false", "reason": "synthetic fixture"}
    groups = {"one": cases[:1], "two": cases[1:]} if len(cases) > 1 else {"one": cases}
    plan = contract.build_plan(manifest, planner, identity(), groups)
    receipts, jobs = [], []
    for number, (group, names) in enumerate(plan["groups"].items(), 1):
        log = "\n".join([*("CAUGHT " + n for n in names), f"{len(names)}/{len(names)} panel mutations caught"])
        receipts.append({"version": 1, "plan_sha256": plan["plan_sha256"], "identity": identity(),
                         "group": group, "job_id": number, "log": log})
        jobs.append({"job_id": number, "group": group, "identity": identity(),
                     "status": "completed", "conclusion": "success"})
    return plan, receipts, jobs


class Receipts(unittest.TestCase):
    def setUp(self):
        self.plan, self.receipts, self.jobs = fixture()

    def check(self):
        return contract.audit(self.plan, self.receipts, self.jobs, identity())

    def test_exact_groups_completed_once_pass(self):
        result = self.check()
        self.assertTrue(result["complete"])
        self.assertEqual(result["expected"], 3)

    def test_all_inventory_independent_of_global_full(self):
        for full in ("true", "false"):
            with self.subTest(full=full):
                plan, receipts, jobs = fixture(full=full)
                self.assertEqual(plan["manifest"]["cases"], ["first", "second", "third"])
                self.assertEqual(plan["planner"]["ui"], "false")
                self.assertTrue(contract.audit(plan, receipts, jobs, identity())["complete"])

    def test_all_planner_rejects_narrow_manifest_even_if_full_false(self):
        narrow = dict(self.plan["manifest"], scope="changed", cases=["first"])
        with self.assertRaises(ValueError):
            contract.build_plan(narrow, self.plan["planner"], identity(), {"one": ["first"]})

    def test_changed_can_keep_selected_or_conservative_all(self):
        for names in (["second"], ["first", "second", "third"]):
            plan, receipts, jobs = fixture(scope="changed", cases=names)
            if len(names) == 3:
                plan = contract.build_plan(dict(plan["manifest"], scope="all"), plan["planner"], identity(), plan["groups"])
                for receipt in receipts:
                    receipt["plan_sha256"] = plan["plan_sha256"]
            self.assertTrue(contract.audit(plan, receipts, jobs, identity())["complete"])

    def test_zero_changed_requires_one_completed_empty_group(self):
        plan, receipts, jobs = fixture(scope="changed", cases=[])
        self.assertTrue(contract.audit(plan, receipts, jobs, identity())["complete"])
        self.assertFalse(contract.audit(plan, [], [], identity())["complete"])
        for groups in ({}, {"one": [], "two": []}):
            with self.assertRaises(ValueError):
                contract.build_plan(plan["manifest"], plan["planner"], identity(), groups)

    def test_constructor_rejects_missing_overlap_foreign_or_reordered_groups(self):
        for groups in ({"one": ["first"]}, {"one": ["first", "second"], "two": ["second", "third"]},
                       {"one": ["first", "second", "other"]}, {"one": ["third", "second", "first"]},
                       {"one": ["first", "second", "third"], "two": []}, {"../one": ["first", "second", "third"]}):
            with self.subTest(groups=groups), self.assertRaises(ValueError):
                contract.build_plan(self.plan["manifest"], self.plan["planner"], identity(), groups)

    def test_inconsistent_full_changed_plan_is_rejected_not_silently_widened(self):
        planner = dict(self.plan["planner"], full="true", mutations="changed")
        with self.assertRaises(ValueError):
            contract.build_plan(self.plan["manifest"], planner, identity(), self.plan["groups"])

    def test_returned_plan_does_not_alias_inputs(self):
        original = copy.deepcopy(self.plan)
        plan = contract.build_plan(original["manifest"], original["planner"], original["identity"], original["groups"])
        original["groups"]["one"].append("wrong")
        original["planner"]["ui"] = "true"
        self.assertEqual(plan["groups"]["one"], ["first"])
        self.assertEqual(plan["planner"]["ui"], "false")

    def test_modified_plan_fails_hash_validation(self):
        self.plan["planner"]["ui"] = "true"
        with self.assertRaises(ValueError):
            self.check()

    def test_every_identity_field_bound_independently(self):
        changes = {"repository": "other/repo", "head_sha": "9" * 40, "base_sha": "9" * 40,
                   "tested_sha": "9" * 40, "tested_tree_sha": "9" * 40, "run_id": 999, "run_attempt": 3}
        for field, value in changes.items():
            for target in ("plan", "receipt", "job", "expected"):
                with self.subTest(field=field, target=target):
                    plan, receipts, jobs = fixture()
                    current = identity()
                    if target == "plan":
                        changed = dict(current, **{field: value})
                        plan = contract.build_plan(plan["manifest"], plan["planner"], changed, plan["groups"])
                    elif target == "receipt":
                        receipts[0]["identity"][field] = value
                    elif target == "job":
                        jobs[0]["identity"][field] = value
                    else:
                        current[field] = value
                    self.assertFalse(contract.audit(plan, receipts, jobs, current)["complete"])

    def test_narrowed_receipt_plan_cannot_replace_trusted_expected_inventory(self):
        narrow_manifest = dict(self.plan["manifest"], scope="changed", cases=["first"])
        narrow_planner = dict(self.plan["planner"], mutations="changed")
        artifact_plan = contract.build_plan(narrow_manifest, narrow_planner, identity(), {"one": ["first"]})
        for digest in (artifact_plan["plan_sha256"], self.plan["plan_sha256"]):
            # Even relabelling a copied artifact with this run's digest/identity
            # cannot make its missing group or cases satisfy the trusted plan.
            receipts = copy.deepcopy(self.receipts[:1])
            receipts[0]["plan_sha256"] = digest
            self.assertFalse(contract.audit(self.plan, receipts, self.jobs, identity())["complete"])

    def test_relabelled_regrouped_logs_cannot_change_expected_membership(self):
        artifact_groups = {"one": ["first", "second"], "two": ["third"]}
        artifact_plan = contract.build_plan(self.plan["manifest"], self.plan["planner"], identity(), artifact_groups)
        for digest in (artifact_plan["plan_sha256"], self.plan["plan_sha256"]):
            receipts = copy.deepcopy(self.receipts)
            for receipt in receipts:
                names = artifact_groups[receipt["group"]]
                receipt["plan_sha256"] = digest
                receipt["log"] = "\n".join([*("CAUGHT " + n for n in names), f"{len(names)}/{len(names)} panel mutations caught"])
            self.assertFalse(contract.audit(self.plan, receipts, self.jobs, identity())["complete"])

    def test_artifact_claims_cannot_replace_successful_job(self):
        for status, conclusion in (("queued", None), ("in_progress", None), ("completed", "failure"),
                                   ("completed", "cancelled"), ("completed", "skipped"),
                                   ("completed", "neutral"), ("completed", None)):
            with self.subTest(status=status, conclusion=conclusion):
                self.jobs[0].update(status=status, conclusion=conclusion)
                self.assertFalse(self.check()["complete"])

    def test_no_missing_or_extra_receipts_or_jobs(self):
        for which in ("receipts", "jobs"):
            for change in ("missing", "repeat", "foreign"):
                with self.subTest(which=which, change=change):
                    self.setUp()
                    items = getattr(self, which)
                    if change == "missing":
                        items.pop()
                    else:
                        extra = copy.deepcopy(items[0])
                        if change == "foreign":
                            extra.update(group="other", job_id=99)
                        items.append(extra)
                    self.assertFalse(self.check()["complete"])

    def test_swapped_logs_fail_even_when_global_union_is_exact(self):
        self.receipts[0]["log"], self.receipts[1]["log"] = self.receipts[1]["log"], self.receipts[0]["log"]
        self.assertFalse(self.check()["complete"])

    def test_job_identity_must_match_own_group(self):
        self.receipts[0]["job_id"], self.receipts[1]["job_id"] = self.receipts[1]["job_id"], self.receipts[0]["job_id"]
        self.assertFalse(self.check()["complete"])

    def test_skipped_summary_truncation_duplicate_or_foreign_case_fail(self):
        for text in ("1/1 panel mutations caught", "CAUGHT first", "CAUGHT first\nCAUGHT first\n2/2 panel mutations caught",
                     "CAUGHT other\n1/1 panel mutations caught", "CAUGHT first\n1/1 panel mutations caught\nSKIPPED (no database) second",
                     "CAUGHT first\n1/1 panel mutations caught\nSURVIVED or invalid: other"):
            with self.subTest(text=text):
                self.receipts[0]["log"] = text
                self.assertFalse(self.check()["complete"])

    def test_selected_summary_is_bound_to_count_and_source_inventory(self):
        base = "CAUGHT first\n1/1 panel mutations caught (selected {} of {} for the change)"
        for count, total, valid in ((1, 3, True), (2, 3, False), (1, 99, False)):
            self.receipts[0]["log"] = base.format(count, total)
            self.assertEqual(self.check()["complete"], valid)

    def test_plan_and_ids_reject_unknown_fields_wrong_types_and_bool(self):
        for value in (True, False, 0, -1, "1", 1.0):
            for field in ("run_id", "run_attempt"):
                bad = dict(identity(), **{field: value})
                with self.assertRaises(ValueError):
                    contract.build_plan(self.plan["manifest"], self.plan["planner"], bad, self.plan["groups"])
        for field, value in (("version", True), ("job_id", True), ("extra", "ignored")):
            receipts = copy.deepcopy(self.receipts)
            receipts[0][field] = value
            with self.assertRaises(ValueError):
                contract.audit(self.plan, receipts, self.jobs, identity())

    def test_non_pr_events_cannot_attest_to_pr_tested_tree(self):
        for event in ("push", "workflow_dispatch", "pull_request_target"):
            bad = dict(identity(), event=event)
            with self.assertRaises(ValueError):
                contract.build_plan(self.plan["manifest"], self.plan["planner"], bad, self.plan["groups"])

    def test_timestamped_logs_pass(self):
        self.receipts[0]["log"] = "\n".join("2026-12-25T05:30:00Z " + n for n in self.receipts[0]["log"].splitlines())
        self.assertTrue(self.check()["complete"])

    def test_cli_plan_audit_and_invalid_input_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = {"manifest": self.plan["manifest"], "planner": self.plan["planner"],
                     "identity": identity(), "groups": self.plan["groups"], "plan": self.plan,
                     "receipts": self.receipts, "jobs": self.jobs}
            for name, value in files.items():
                (root / name).write_text(json.dumps(value))
            def run(command, names):
                return subprocess.run([sys.executable, contract.__file__, command, *(str(root / n) for n in names)],
                                      text=True, capture_output=True)
            made = run("plan", ("manifest", "planner", "identity", "groups"))
            self.assertEqual(made.returncode, 0, made.stderr)
            self.assertEqual(json.loads(made.stdout), self.plan)
            names = ("plan", "receipts", "jobs", "identity")
            passed = run("audit", names)
            self.assertEqual(passed.returncode, 0, passed.stderr)
            (root / "jobs").write_text("[]")
            self.assertEqual(run("audit", names).returncode, 1)
            (root / "jobs").write_text('{"x":1,"x":2}')
            self.assertEqual(run("audit", names).returncode, 2)
            (root / "jobs").write_text("NaN")
            self.assertEqual(run("audit", names).returncode, 2)


if __name__ == "__main__":
    unittest.main()
