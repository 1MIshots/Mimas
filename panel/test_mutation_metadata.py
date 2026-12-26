"""Inert Actions snapshot fixtures; no network, Go or mutation runner."""

import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import mutation_metadata as metadata
import mutation_receipts as receipts


def identity():
    return {"repository": "owner/repo", "event": "pull_request", "head_sha": "1" * 40,
            "base_sha": "2" * 40, "tested_sha": "3" * 40, "tested_tree_sha": "4" * 40,
            "run_id": 101, "run_attempt": 2}


def pages(kind, rows):
    return [{"path": metadata.endpoint(identity(), kind, n // 100 + 1),
             "body": {"total_count": len(rows), kind: rows[n:n + 100]}}
            for n in range(0, max(1, len(rows)), 100)]


def fixture(scope="all", full="false", cases=None):
    names = ["fixture-a", "fixture-b"] if cases is None else cases
    groups = {"one": names[:1], "two": names[1:]} if len(names) > 1 else {"one": names}
    manifest = {"version": 1, "source_sha256": "a" * 64, "source_count": 2,
                "scope": scope, "cases": names}
    planner = {"full": full, "panel": "true", "mutations": scope, "ui": "false"}
    plan = receipts.build_plan(manifest, planner, identity(), groups)
    root = "https://api.github.com/repos/owner/repo/actions"
    jobs, artifacts, downloads = [], [], []
    for number, (group, assigned) in enumerate(groups.items(), 1):
        jobs.append({"id": number, "name": metadata.job_name(group), "run_id": 101,
                     "head_sha": "5" * 40, "run_url": root + "/runs/101",
                     "url": root + "/jobs/" + str(number),
                     "status": "completed", "conclusion": "success"})
        artifacts.append({"id": number + 10, "name": metadata.artifact_name(identity(), group),
                          "expired": False, "workflow_run": {"id": 101, "head_sha": "5" * 40}})
        log = "\n".join([*("CAUGHT " + n for n in assigned),
                          f"{len(assigned)}/{len(assigned)} panel mutations caught"])
        downloads.append({"artifact_id": number + 10, "receipt": {
            "version": 1, "plan_sha256": plan["plan_sha256"], "identity": identity(),
            "group": group, "job_id": number, "log": log}})
    return {"plan": plan, "context": {"identity": identity(), "api_head_sha": "5" * 40},
            "job_pages": pages("jobs", jobs), "artifact_pages": pages("artifacts", artifacts),
            "downloads": downloads}


class Metadata(unittest.TestCase):
    def setUp(self):
        self.data = fixture()

    def check(self):
        d = self.data
        return metadata.audit(d["plan"], d["context"]["identity"], d["context"]["api_head_sha"],
                              d["job_pages"], d["artifact_pages"], d["downloads"])

    def invalid(self):
        with self.assertRaises((ValueError, TypeError)):
            self.check()

    def test_exact_snapshot_success_and_detached_inputs(self):
        original = copy.deepcopy(self.data)
        self.assertEqual(self.check(), {"complete": True, "groups": 2, "expected": 2, "problems": []})
        self.assertEqual(self.data, original)

    def test_scope_and_global_full_are_not_conflated(self):
        for full, scope, cases in (("true", "all", None), ("false", "all", None),
                                   ("false", "changed", ["fixture-b"]), ("false", "changed", [])):
            with self.subTest(full=full, scope=scope, cases=cases):
                self.data = fixture(scope, full, cases)
                self.assertTrue(self.check()["complete"])
                self.assertEqual(self.data["plan"]["planner"]["ui"], "false")

    def test_api_head_is_separate_from_tested_checkout(self):
        self.assertNotEqual(self.data["context"]["api_head_sha"], identity()["tested_sha"])
        self.assertTrue(self.check()["complete"])
        self.data["job_pages"][0]["body"]["jobs"][0]["head_sha"] = identity()["tested_sha"]
        self.invalid()

    def test_invalid_api_head(self):
        for bad in (None, True, 5, "1" * 39, "G" * 40):
            with self.subTest(bad=bad):
                self.data["context"]["api_head_sha"] = bad
                self.invalid()

    def test_current_plan_identity_required(self):
        self.data["context"]["identity"]["run_attempt"] = 3
        self.invalid()

    def test_unsupported_events_fail_without_fabricated_pr_fields(self):
        for event in ("push", "workflow_dispatch", "pull_request_target"):
            with self.subTest(event=event):
                self.data = fixture()
                self.data["context"]["identity"]["event"] = event
                self.invalid()

    def test_request_path_is_attempt_specific_not_latest(self):
        path = self.data["job_pages"][0]["path"]
        for bad in (path.replace("/attempts/2", ""), path.replace("/attempts/2", "/attempts/1"),
                    path.replace("owner/repo", "other/repo"), path.replace("runs/101", "runs/99"),
                    path + "&filter=latest", "https://api.github.com" + path):
            with self.subTest(path=bad):
                self.data["job_pages"][0]["path"] = bad
                self.invalid()
        self.data["job_pages"][0]["path"] = path

    def test_paginated_jobs_and_artifacts_with_unrelated_rows(self):
        for kind in ("jobs", "artifacts"):
            key = "job_pages" if kind == "jobs" else "artifact_pages"
            records = self.data[key][0]["body"][kind]
            for number in range(1000, 1100):
                extra = copy.deepcopy(records[0])
                extra.update(id=number, name="unrelated-" + str(number))
                if kind == "jobs":
                    extra.update(url=f"https://api.github.com/repos/owner/repo/actions/jobs/{number}",
                                 status="completed", conclusion="skipped")
                records.append(extra)
            self.data[key] = pages(kind, records)
        self.assertEqual(len(self.data["job_pages"]), 2)
        self.assertEqual(len(self.data["artifact_pages"]), 2)
        self.assertTrue(self.check()["complete"])

    def test_missing_page_and_truncated_final_page_fail_closed(self):
        for kind, key in (("jobs", "job_pages"), ("artifacts", "artifact_pages")):
            with self.subTest(kind=kind):
                self.data = fixture()
                self.data[key][0]["body"]["total_count"] = 101
                self.invalid()
                self.data[key][0]["body"]["total_count"] = 3
                self.invalid()

    def test_duplicate_page_endpoint_or_ids_fail(self):
        for key in ("job_pages", "artifact_pages"):
            with self.subTest(key=key):
                self.data = fixture()
                self.data[key].append(copy.deepcopy(self.data[key][0]))
                self.invalid()
        for kind, key in (("jobs", "job_pages"), ("artifacts", "artifact_pages")):
            self.data = fixture()
            self.data[key][0]["body"][kind][1]["id"] = 1 if kind == "jobs" else 11
            self.invalid()

    def test_page_totals_boolean_negative_and_bounds_rejected(self):
        for total in (True, -1, 10001, "2"):
            with self.subTest(total=total):
                self.data["job_pages"][0]["body"]["total_count"] = total
                self.invalid()

    def test_page_shape_and_record_id_types(self):
        for field in ("path", "body"):
            self.data = fixture()
            del self.data["job_pages"][0][field]
            self.invalid()
        for ident in (True, None, 0, "1", 1.0):
            self.data = fixture()
            self.data["job_pages"][0]["body"]["jobs"][0]["id"] = ident
            self.invalid()

    def test_all_job_run_bindings_checked(self):
        for field, value in (("run_id", 999), ("run_id", True), ("head_sha", "9" * 40),
                             ("run_url", "https://example.test/untrusted"),
                             ("url", "https://api.github.com/repos/other/repo/actions/jobs/1")):
            with self.subTest(field=field, value=value):
                self.data = fixture()
                self.data["job_pages"][0]["body"]["jobs"][0][field] = value
                self.invalid()

    def test_optional_job_attempt_is_checked_if_present(self):
        job = self.data["job_pages"][0]["body"]["jobs"][0]
        job["run_attempt"] = 2
        self.assertTrue(self.check()["complete"])
        for attempt in (1, True, "2", 2.0):
            job["run_attempt"] = attempt
            self.invalid()

    def test_unplanned_group_job_cannot_be_ignored(self):
        self.data["job_pages"][0]["body"]["jobs"][0]["name"] = metadata.job_name("foreign")
        self.invalid()

    def test_same_job_group_name_cannot_fill_two_groups(self):
        jobs = self.data["job_pages"][0]["body"]["jobs"]
        jobs[1]["name"] = jobs[0]["name"]
        self.assertFalse(self.check()["complete"])

    def test_missing_group_job_cannot_be_replaced_by_receipt_claim(self):
        self.data["job_pages"][0]["body"]["jobs"][0]["name"] = "unrelated"
        self.assertFalse(self.check()["complete"])

    def test_every_group_job_must_succeed(self):
        for status, conclusion in (("in_progress", None), ("completed", "failure"),
                                   ("completed", "cancelled"), ("completed", "skipped"),
                                   ("completed", "neutral"), ("completed", None)):
            with self.subTest(status=status, conclusion=conclusion):
                job = self.data["job_pages"][0]["body"]["jobs"][0]
                job.update(status=status, conclusion=conclusion)
                self.assertFalse(self.check()["complete"])

    def test_old_attempt_artifact_listed_does_not_count(self):
        artifact = self.data["artifact_pages"][0]["body"]["artifacts"][0]
        artifact["name"] = metadata.artifact_name(dict(identity(), run_attempt=1), "one")
        self.invalid()

    def test_old_attempt_artifact_may_remain_without_being_used(self):
        artifacts = self.data["artifact_pages"][0]["body"]["artifacts"]
        old = copy.deepcopy(artifacts[0])
        old.update(id=99, name=metadata.artifact_name(dict(identity(), run_attempt=1), "one"))
        self.data["artifact_pages"] = pages("artifacts", artifacts + [old])
        self.assertTrue(self.check()["complete"])
        self.data["downloads"][0]["artifact_id"] = 99
        self.invalid()

    def test_current_artifact_must_be_live_and_bound_to_run(self):
        for field, value in (("expired", True), ("expired", 0), ("workflow_run", None),
                             ("workflow_run", {"id": 99, "head_sha": "5" * 40}),
                             ("workflow_run", {"id": 101, "head_sha": "9" * 40})):
            with self.subTest(field=field, value=value):
                self.data = fixture()
                self.data["artifact_pages"][0]["body"]["artifacts"][0][field] = value
                self.invalid()

    def test_duplicate_current_artifact_name_is_ambiguous(self):
        artifacts = self.data["artifact_pages"][0]["body"]["artifacts"]
        extra = copy.deepcopy(artifacts[0])
        extra["id"] = 99
        self.data["artifact_pages"] = pages("artifacts", artifacts + [extra])
        self.invalid()

    def test_extra_current_group_artifact_rejected(self):
        self.data["artifact_pages"][0]["body"]["artifacts"][0]["name"] = metadata.artifact_name(identity(), "foreign")
        self.invalid()

    def test_filtered_artifact_listing_is_not_complete_run_listing(self):
        self.data["artifact_pages"][0]["path"] += "&name=arbitrary"
        self.invalid()

    def test_matrix_shared_output_mapping_cannot_supply_receipts(self):
        self.data["downloads"] = {"receipt": self.data["downloads"][-1]["receipt"]}
        self.invalid()

    def test_duplicate_or_missing_individual_download(self):
        self.data["downloads"] = self.data["downloads"][:1]
        self.invalid()
        self.data = fixture()
        self.data["downloads"][1] = copy.deepcopy(self.data["downloads"][0])
        self.invalid()

    def test_artifact_payload_cannot_change_assigned_group(self):
        self.data["downloads"][0]["receipt"]["group"] = "two"
        self.invalid()

    def test_artifact_payload_cannot_change_job_or_attempt_or_plan(self):
        for field, value in (("job_id", 2), ("plan_sha256", "b" * 64),
                             ("identity", dict(identity(), run_attempt=1))):
            with self.subTest(field=field):
                self.data = fixture()
                self.data["downloads"][0]["receipt"][field] = value
                self.assertFalse(self.check()["complete"])

    def test_artifact_log_cannot_change_exact_membership(self):
        self.data["downloads"][0]["receipt"]["log"] = "CAUGHT fixture-b\n1/1 panel mutations caught"
        self.assertFalse(self.check()["complete"])

    def test_cli_success_incomplete_invalid_duplicate_json_and_sanitized_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def run():
                return subprocess.run([sys.executable, metadata.__file__,
                                       *(str(root / name) for name in ("plan", "context", "job_pages", "artifact_pages", "downloads"))],
                                      text=True, capture_output=True)
            def save():
                for name, value in self.data.items():
                    (root / name).write_text(json.dumps(value), encoding="utf-8")
            save()
            good = run()
            self.assertEqual(good.returncode, 0, good.stderr)
            self.assertTrue(json.loads(good.stdout)["complete"])
            self.data["job_pages"][0]["body"]["jobs"][0]["conclusion"] = "cancelled"
            save()
            self.assertEqual(run().returncode, 1)
            (root / "downloads").write_text('{"secret":"DO_NOT_ECHO","secret":"also"}')
            result = run()
            self.assertEqual(result.returncode, 2)
            self.assertNotIn("DO_NOT_ECHO", result.stderr + result.stdout)
            self.assertNotIn(str(root), result.stderr)
            (root / "downloads").write_text("NaN")
            self.assertEqual(run().returncode, 2)
            (root / "downloads").unlink()
            self.assertEqual(run().returncode, 2)


if __name__ == "__main__":
    unittest.main()
