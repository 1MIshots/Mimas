"""Independent synthetic receipt scenarios; no Go, network, DB or mutation runner."""

import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import mutation_receipts as receipts


NAMES = ["synthetic one", "synthetic two", "synthetic three", "synthetic four"]
IDENTITY = {
    "repository": "fixture/project",
    "event": "pull_request",
    "head_sha": "1" * 40,
    "base_sha": "2" * 40,
    "tested_sha": "3" * 40,
    "tested_tree_sha": "4" * 40,
    "run_id": 100,
    "run_attempt": 2,
}
PLANNER = {
    "panel": "true", "full": "false", "mutations": "all",
    "docs": "true", "go": "false", "ui": "false", "nginx": "false",
    "reason": "migration is shared Panel code",
}
MANIFEST = {
    "version": 1,
    "source_sha256": hashlib.sha256(b"four synthetic fixture names, no source executed").hexdigest(),
    "scope": "all", "cases": NAMES, "source_count": len(NAMES),
}
GROUPS = {"east": [NAMES[0], NAMES[2]], "west": [NAMES[1], NAMES[3]]}


def log(names):
    return "\n".join([*("CAUGHT " + name for name in names),
                       f"{len(names)}/{len(names)} panel mutations caught"])


def fixture(planner=None, manifest=None, groups=None):
    planner = copy.deepcopy(PLANNER if planner is None else planner)
    manifest = copy.deepcopy(MANIFEST if manifest is None else manifest)
    groups = copy.deepcopy(GROUPS if groups is None else groups)
    plan = receipts.build_plan(manifest, planner, copy.deepcopy(IDENTITY), groups)
    reports, jobs = [], []
    for number, (group, names) in enumerate(groups.items(), 201):
        reports.append({"version": 1, "plan_sha256": plan["plan_sha256"],
                        "identity": copy.deepcopy(IDENTITY), "group": group,
                        "job_id": number, "log": log(names)})
        jobs.append({"job_id": number, "group": group, "identity": copy.deepcopy(IDENTITY),
                     "status": "completed", "conclusion": "success"})
    return plan, reports, jobs


class IndependentReceiptScenarios(unittest.TestCase):
    def setUp(self):
        self.plan, self.reports, self.jobs = fixture()

    def result(self, identity=None):
        return receipts.audit(self.plan, self.reports, self.jobs,
                              copy.deepcopy(IDENTITY if identity is None else identity))

    def assert_rejected(self, identity=None):
        # A malformed envelope may be rejected before normal outcome accounting.
        try:
            result = self.result(identity)
        except ValueError:
            return
        self.assertIs(result["complete"], False, result)
        self.assertTrue(result["problems"], result)

    def test_complete_disjoint_groups_succeed_with_reordered_collection(self):
        self.reports.reverse()
        self.jobs.reverse()
        result = self.result()
        self.assertIs(result["complete"], True)
        self.assertEqual((result["groups"], result["expected"]), (2, 4))

    def test_global_full_false_does_not_reduce_all_inventory(self):
        self.assertEqual(self.plan["manifest"]["cases"], NAMES)
        self.assertEqual(self.plan["manifest"]["scope"], "all")
        self.assertEqual(self.plan["planner"], PLANNER)
        self.assertEqual(self.plan["planner"]["go"], "false")
        self.assertIs(self.result()["complete"], True)

    def test_real_planner_full_and_selective_shapes_keep_all(self):
        for full in ("true", "false"):
            with self.subTest(full=full):
                planner = dict(PLANNER, full=full, mutations="all")
                plan, reports, jobs = fixture(planner=planner)
                result = receipts.audit(plan, reports, jobs, copy.deepcopy(IDENTITY))
                self.assertIs(result["complete"], True)
                self.assertEqual(plan["manifest"]["cases"], NAMES)
                self.assertEqual(plan["planner"], planner)

    def test_all_mode_refuses_changed_subset_even_if_groups_cover_it(self):
        manifest = dict(MANIFEST, scope="changed", cases=NAMES[:1])
        with self.assertRaises(ValueError):
            fixture(manifest=manifest, groups={"only": NAMES[:1]})

    def test_changed_mode_covers_exact_subset_not_global_full(self):
        planner = dict(PLANNER, mutations="changed")
        manifest = dict(MANIFEST, scope="changed", cases=[NAMES[1], NAMES[3]])
        plan, reports, jobs = fixture(planner=planner, manifest=manifest,
                                     groups={"only": [NAMES[1], NAMES[3]]})
        self.assertIs(receipts.audit(plan, reports, jobs, copy.deepcopy(IDENTITY))["complete"], True)
        reports[0]["log"] = log(NAMES)
        self.assertIs(receipts.audit(plan, reports, jobs, copy.deepcopy(IDENTITY))["complete"], False)

    def test_empty_changed_still_requires_a_successful_empty_group(self):
        planner = dict(PLANNER, mutations="changed")
        manifest = dict(MANIFEST, scope="changed", cases=[])
        plan, reports, jobs = fixture(planner=planner, manifest=manifest, groups={"empty": []})
        self.assertIs(receipts.audit(plan, reports, jobs, copy.deepcopy(IDENTITY))["complete"], True)
        self.assertIs(receipts.audit(plan, [], jobs, copy.deepcopy(IDENTITY))["complete"], False)
        reports[0]["log"] = ""
        self.assertIs(receipts.audit(plan, reports, jobs, copy.deepcopy(IDENTITY))["complete"], False)

    def test_planner_rejects_missing_invalid_or_inconsistent_mode(self):
        for key, value in (("mutations", "none"), ("mutations", True), ("full", False),
                           ("panel", "false")):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                fixture(planner=dict(PLANNER, **{key: value}))
        planner = dict(PLANNER)
        del planner["mutations"]
        with self.assertRaises(ValueError):
            fixture(planner=planner)

    def test_plan_rejects_non_partitioning_membership(self):
        alternatives = [
            {},
            {"east": NAMES[:2]},
            {"east": NAMES, "west": [NAMES[0]]},
            {"east": NAMES + ["foreign"]},
            {"east": [NAMES[0], NAMES[0], *NAMES[1:]]},
            {"east": list(reversed(NAMES))},
            {"east": NAMES, "empty": []},
        ]
        for groups in alternatives:
            with self.subTest(groups=groups), self.assertRaises(ValueError):
                fixture(groups=groups)

    def test_results_cannot_trade_groups_even_when_global_coverage_is_exact(self):
        self.reports[0]["log"], self.reports[1]["log"] = self.reports[1]["log"], self.reports[0]["log"]
        self.assert_rejected()

    def test_missing_extra_or_duplicate_report_never_passes(self):
        original = copy.deepcopy(self.reports)
        for reports in ([], original[:1], original + [original[0]],
                        original + [dict(original[0], group="foreign", job_id=999)]):
            with self.subTest(count=len(reports)):
                self.reports = copy.deepcopy(reports)
                self.assert_rejected()

    def test_missing_extra_or_duplicate_authoritative_job_never_passes(self):
        original = copy.deepcopy(self.jobs)
        for jobs in ([], original[:1], original + [original[0]],
                     original + [dict(original[0], group="foreign", job_id=999)]):
            with self.subTest(count=len(jobs)):
                self.jobs = copy.deepcopy(jobs)
                self.assert_rejected()

    def test_successful_log_does_not_replace_authoritative_job_status(self):
        original = copy.deepcopy(self.jobs)
        for status, conclusion in (("in_progress", None), ("queued", None),
                                   ("completed", "failure"), ("completed", "cancelled"),
                                   ("completed", "skipped"), ("completed", "neutral"),
                                   ("completed", "timed_out"), ("completed", None),
                                   ("success", "success")):
            with self.subTest(status=status, conclusion=conclusion):
                self.jobs = copy.deepcopy(original)
                self.jobs[0].update(status=status, conclusion=conclusion)
                self.assert_rejected()

    def test_report_and_job_must_bind_same_group_and_job(self):
        original_reports, original_jobs = copy.deepcopy(self.reports), copy.deepcopy(self.jobs)
        for target, key, value in (("reports", "job_id", 999), ("reports", "group", "foreign"),
                                   ("jobs", "group", "foreign"), ("jobs", "job_id", 999)):
            with self.subTest(target=target, key=key):
                self.reports, self.jobs = copy.deepcopy(original_reports), copy.deepcopy(original_jobs)
                getattr(self, target)[0][key] = value
                self.assert_rejected()

    def test_each_identity_field_binds_report_and_authoritative_job(self):
        original_reports, original_jobs = copy.deepcopy(self.reports), copy.deepcopy(self.jobs)
        replacements = {"repository": "foreign/project", "event": "workflow_dispatch",
                        "head_sha": "a" * 40, "base_sha": "b" * 40,
                        "tested_sha": "c" * 40, "tested_tree_sha": "d" * 40,
                        "run_id": 101, "run_attempt": 1}
        for target in ("reports", "jobs"):
            for key, value in replacements.items():
                with self.subTest(target=target, key=key):
                    self.reports, self.jobs = copy.deepcopy(original_reports), copy.deepcopy(original_jobs)
                    getattr(self, target)[0]["identity"][key] = value
                    self.assert_rejected()

    def test_expected_identity_rejects_old_base_merge_tree_or_attempt(self):
        for key, value in (("base_sha", "e" * 40), ("tested_sha", "f" * 40),
                           ("tested_tree_sha", "a" * 40), ("run_attempt", 3)):
            with self.subTest(key=key):
                self.assert_rejected(dict(IDENTITY, **{key: value}))

    def test_partial_rerun_cannot_combine_old_and_new_successes(self):
        self.reports[0]["identity"]["run_attempt"] = 1
        self.jobs[0]["identity"]["run_attempt"] = 1
        self.assert_rejected()

    def test_even_uniform_old_attempt_receipts_need_current_expected_identity(self):
        for item in self.reports + self.jobs:
            item["identity"]["run_attempt"] = 1
        self.assert_rejected()

    def test_plan_and_receipt_checksum_changes_are_rejected(self):
        self.reports[0]["plan_sha256"] = "a" * 64
        self.assert_rejected()
        self.plan, self.reports, self.jobs = fixture()
        self.plan["planner"]["reason"] = "edited after planning"
        self.assert_rejected()

    def test_plan_partition_cannot_be_edited_after_receipts(self):
        self.plan["groups"]["east"], self.plan["groups"]["west"] = (
            self.plan["groups"]["west"], self.plan["groups"]["east"])
        self.assert_rejected()

    def test_truncated_summary_only_skipped_or_survived_log_fails(self):
        good = self.reports[0]["log"]
        for bad in ("", "2/2 panel mutations caught", good.rsplit("\n", 1)[0],
                    good + "\nSKIPPED (no database) irrelevant",
                    good + "\nSURVIVED or invalid: irrelevant",
                    good + "\nCAUGHT synthetic one"):
            with self.subTest(log=bad):
                self.reports[0]["log"] = bad
                self.assert_rejected()

    def test_duplicate_or_foreign_case_cannot_fill_missing_case(self):
        for names in ([NAMES[0], NAMES[0]], [NAMES[0], "foreign"]):
            with self.subTest(names=names):
                self.reports[0]["log"] = log(names)
                self.assert_rejected()

    def test_actions_timestamped_logs_work_without_executing_cases(self):
        for report in self.reports:
            report["log"] = "\n".join("2026-12-25T05:10:00.123Z " + line
                                      for line in report["log"].splitlines())
        self.assertIs(self.result()["complete"], True)

    def test_non_numeric_boolean_identifiers_or_attempts_do_not_pass(self):
        for key in ("run_id", "run_attempt"):
            for value in (True, False, 0, -1, "2"):
                with self.subTest(key=key, value=value):
                    identity = dict(IDENTITY, **{key: value})
                    with self.assertRaises(ValueError):
                        receipts.build_plan(copy.deepcopy(MANIFEST), copy.deepcopy(PLANNER), identity,
                                            copy.deepcopy(GROUPS))
        for value in (True, False, 0, -1, "201"):
            with self.subTest(job_id=value):
                self.plan, self.reports, self.jobs = fixture()
                self.reports[0]["job_id"] = value
                self.jobs[0]["job_id"] = value
                self.assert_rejected()


    def test_full_planner_cannot_claim_changed_mutations(self):
        manifest = dict(MANIFEST, scope="changed", cases=NAMES[:1])
        with self.assertRaises(ValueError):
            fixture(planner=dict(PLANNER, full="true", mutations="changed"),
                    manifest=manifest, groups={"only": NAMES[:1]})

    def test_built_plan_detaches_all_mutable_input_collections(self):
        manifest, planner, identity, groups = map(copy.deepcopy,
                                                 (MANIFEST, PLANNER, IDENTITY, GROUPS))
        plan = receipts.build_plan(manifest, planner, identity, groups)
        manifest["cases"].clear()
        planner["mutations"] = "changed"
        identity["run_attempt"] = 999
        groups["east"].clear()
        self.assertEqual(plan["manifest"], MANIFEST)
        self.assertEqual(plan["planner"], PLANNER)
        self.assertEqual(plan["identity"], IDENTITY)
        self.assertEqual(plan["groups"], GROUPS)

    def test_unknown_or_missing_identity_and_receipt_fields_fail(self):
        for missing in IDENTITY:
            with self.subTest(missing=missing):
                identity = dict(IDENTITY)
                del identity[missing]
                with self.assertRaises(ValueError):
                    receipts.build_plan(copy.deepcopy(MANIFEST), copy.deepcopy(PLANNER),
                                        identity, copy.deepcopy(GROUPS))
        self.reports[0]["claimed_safe"] = True
        self.assert_rejected()
        self.plan, self.reports, self.jobs = fixture()
        del self.reports[0]["plan_sha256"]
        self.assert_rejected()

    def test_cli_build_and_audit_positive_negative_and_bad_json(self):
        script = str(Path(receipts.__file__).resolve())
        with tempfile.TemporaryDirectory(prefix="mimas-receipt-contract-test-") as temporary:
            root = Path(temporary)
            paths = {name: root / (name + ".json") for name in
                     ("manifest", "planner", "identity", "groups", "plan", "receipts", "jobs")}
            for name, value in (("manifest", MANIFEST), ("planner", PLANNER),
                                ("identity", IDENTITY), ("groups", GROUPS),
                                ("receipts", self.reports), ("jobs", self.jobs)):
                paths[name].write_text(json.dumps(value), encoding="utf-8")
            built = subprocess.run([sys.executable, script, "plan",
                                    *(str(paths[n]) for n in ("manifest", "planner", "identity", "groups"))],
                                   capture_output=True, text=True, timeout=10)
            self.assertEqual(built.returncode, 0, built.stderr)
            paths["plan"].write_text(built.stdout, encoding="utf-8")
            command = [sys.executable, script, "audit",
                       *(str(paths[n]) for n in ("plan", "receipts", "jobs", "identity"))]
            success = subprocess.run(command, capture_output=True, text=True, timeout=10)
            self.assertEqual(success.returncode, 0, success.stderr)
            self.assertIs(json.loads(success.stdout)["complete"], True)
            wrong_jobs = copy.deepcopy(self.jobs)
            wrong_jobs[0]["conclusion"] = "failure"
            paths["jobs"].write_text(json.dumps(wrong_jobs), encoding="utf-8")
            failure = subprocess.run(command, capture_output=True, text=True, timeout=10)
            self.assertEqual(failure.returncode, 1, failure.stderr)
            self.assertIs(json.loads(failure.stdout)["complete"], False)
            for invalid in ('{"private-fixture-sentinel": NaN}', '{"x": 1, "x": 2}', 'not-json-private-fixture-sentinel'):
                with self.subTest(invalid=invalid):
                    paths["jobs"].write_text(invalid, encoding="utf-8")
                    bad = subprocess.run(command, capture_output=True, text=True, timeout=10)
                    self.assertEqual(bad.returncode, 2, bad.stderr)
                    self.assertNotIn("private-fixture-sentinel", bad.stderr + bad.stdout)


    def test_exact_live_classifier_shapes_preserve_unrelated_skips(self):
        path = Path(__file__).resolve().parents[1] / ".github/ci/changes.py"
        spec = importlib.util.spec_from_file_location("receipt_fixture_changes", path)
        changes = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(changes)
        full = changes.classify([("M", ".github/ci/verdict.py")], exists=lambda p: p == "web/package.json")
        migration = changes.classify([("A", "panel/migrations/00035_backup_telegram_token.sql")],
                                     exists=lambda p: p == "web/package.json")
        self.assertEqual((full["full"], full["mutations"]), ("true", "all"))
        self.assertEqual((migration["full"], migration["mutations"]), ("false", "all"))
        self.assertEqual(migration["nginx"], "false")
        for planner in (full, migration):
            with self.subTest(full=planner["full"]):
                plan, reports, jobs = fixture(planner=planner)
                self.assertEqual(plan["planner"], planner)
                self.assertEqual(plan["manifest"]["cases"], NAMES)
                self.assertIs(receipts.audit(plan, reports, jobs, copy.deepcopy(IDENTITY))["complete"], True)

    def test_selected_summary_must_match_local_group_and_global_inventory(self):
        original = copy.deepcopy(self.reports)
        for report in self.reports:
            report["log"] += " (selected 2 of 4 for the change)"
        self.assertIs(self.result()["complete"], True)
        for count, total in ((1, 4), (2, 999), (4, 4)):
            with self.subTest(count=count, total=total):
                self.reports = copy.deepcopy(original)
                self.reports[0]["log"] += f" (selected {count} of {total} for the change)"
                self.assert_rejected()


if __name__ == "__main__":
    unittest.main()
