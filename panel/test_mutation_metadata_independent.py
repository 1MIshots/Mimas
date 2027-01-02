"""Independent inert Actions metadata and per-group artifact acceptance fixtures."""

import copy
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import mutation_metadata as metadata
import mutation_partition as partition
import mutation_receipts as receipts

IDENTITY = {
    "repository": "fixture/project", "event": "pull_request",
    "head_sha": "1" * 40, "base_sha": "2" * 40,
    "tested_sha": "3" * 40, "tested_tree_sha": "4" * 40,
    "run_id": 4321, "run_attempt": 3,
}
# Deliberately separate API head from both claimed PR and tested checkout SHA.
API_SHA = "9" * 40
NAMES = ["fixture red", "fixture green", "fixture blue", "fixture gold"]
ROOT = "https://api.github.com/repos/fixture/project/actions"
PLANNER = {"full": "false", "panel": "true", "mutations": "all", "ui": "false", "go": "false"}


def pages(records, kind):
    prefix = "/repos/fixture/project/actions/runs/4321"
    if kind == "jobs":
        prefix += "/attempts/3"
    count = max(1, (len(records) + 99) // 100)
    return [{"path": f"{prefix}/{kind}?per_page=100&page={i + 1}",
             "body": {"total_count": len(records), kind: records[100 * i:100 * (i + 1)]}}
            for i in range(count)]


def job(ident, name):
    return {"id": ident, "run_id": 4321, "head_sha": API_SHA,
            "run_url": ROOT + "/runs/4321", "url": ROOT + f"/jobs/{ident}",
            "name": name, "status": "completed", "conclusion": "success"}


def artifact(ident, name):
    return {"id": ident, "name": name, "expired": False,
            "workflow_run": {"id": 4321, "head_sha": API_SHA}}


def fixture(groups=None):
    if groups is None:
        groups = {"north": NAMES[:2], "south": NAMES[2:]}
    manifest = {"version": 1, "source_sha256": "a" * 64, "scope": "all",
                "cases": NAMES, "source_count": len(NAMES)}
    plan = receipts.build_plan(copy.deepcopy(manifest), copy.deepcopy(PLANNER),
                               copy.deepcopy(IDENTITY), copy.deepcopy(groups))
    jobs, artifacts, downloads = [], [], []
    for i, (group, names) in enumerate(groups.items(), 1):
        jobs.append(job(100 + i, "mimas-panel-group-" + group))
        artifacts.append(artifact(200 + i, f"mimas-panel-receipt-4321-3-{group}"))
        report = {"version": 1, "plan_sha256": plan["plan_sha256"],
                  "identity": copy.deepcopy(IDENTITY), "group": group, "job_id": 100 + i,
                  "log": "\n".join([*("CAUGHT " + n for n in names),
                                      f"{len(names)}/{len(names)} panel mutations caught"])}
        downloads.append({"artifact_id": 200 + i, "receipt": report})
    return plan, jobs, artifacts, downloads


class IndependentMetadataScenarios(unittest.TestCase):
    def setUp(self):
        self.plan, self.jobs, self.artifacts, self.downloads = fixture()

    def audit(self, job_pages=None, artifact_pages=None, downloads=None,
              identity=None, api_sha=API_SHA):
        return metadata.audit(self.plan, copy.deepcopy(IDENTITY if identity is None else identity), api_sha,
                              pages(self.jobs, "jobs") if job_pages is None else job_pages,
                              pages(self.artifacts, "artifacts") if artifact_pages is None else artifact_pages,
                              self.downloads if downloads is None else downloads)

    def reject(self, **kwargs):
        try:
            outcome = self.audit(**kwargs)
        except (ValueError, TypeError, KeyError):
            return
        self.assertIs(outcome["complete"], False, outcome)
        self.assertTrue(outcome["problems"])

    def test_complete_reordered_receipts_and_unrelated_skipped_jobs_pass(self):
        self.jobs.insert(1, dict(job(77, "ui"), conclusion="skipped"))
        self.downloads.reverse()
        self.artifacts.reverse()
        with mock.patch.object(socket, "create_connection", side_effect=AssertionError("no network")), \
                mock.patch("subprocess.run", side_effect=AssertionError("no processes")):
            outcome = self.audit()
        self.assertEqual(outcome, {"complete": True, "groups": 2, "expected": 4, "problems": []})

    def test_successful_two_page_jobs_and_artifacts_uses_exact_tail(self):
        self.jobs = [job(500 + i, "unrelated-%d" % i) for i in range(99)] + self.jobs
        self.artifacts = [artifact(900 + i, "unrelated-%d" % i) for i in range(99)] + self.artifacts
        job_pages, artifact_pages = pages(self.jobs, "jobs"), pages(self.artifacts, "artifacts")
        self.assertEqual([len(x["body"]["jobs"]) for x in job_pages], [100, 1])
        self.assertTrue(self.audit(job_pages=job_pages, artifact_pages=artifact_pages)["complete"])
        self.reject(job_pages=job_pages[:1], artifact_pages=artifact_pages)
        self.reject(job_pages=job_pages, artifact_pages=artifact_pages[:1])

    def test_bad_pagination_endpoints_page_order_and_totals_are_rejected(self):
        self.jobs += [job(500 + i, "unrelated-%d" % i) for i in range(99)]
        original = pages(self.jobs, "jobs")
        for path in (original[0]["path"].replace("/attempts/3", ""),
                     original[0]["path"].replace("/attempts/3", "/attempts/2"),
                     original[0]["path"].replace("page=1", "page=2"),
                     original[0]["path"] + "&filter=latest",
                     original[0]["path"].replace("fixture/project", "foreign/project")):
            with self.subTest(path=path):
                bad = copy.deepcopy(original)
                bad[0]["path"] = path
                self.reject(job_pages=bad)
        for total in (100, 102, True, -1, 10001, "101"):
            with self.subTest(total=total):
                bad = copy.deepcopy(original)
                bad[1]["body"]["total_count"] = total
                self.reject(job_pages=bad)
        self.reject(job_pages=list(reversed(original)))
        self.reject(job_pages=original + [copy.deepcopy(original[-1])])

    def test_duplicate_ids_truncated_or_oversized_pages_do_not_pass(self):
        for kind in ("jobs", "artifacts"):
            with self.subTest(kind=kind):
                records = copy.deepcopy(getattr(self, kind))
                for invalid in (records + [records[0]], records[:-1]):
                    kwargs = {"job_pages" if kind == "jobs" else "artifact_pages": pages(invalid, kind)}
                    self.reject(**kwargs)
                bad = pages(records, kind)
                bad[0]["body"][kind].pop()
                self.reject(**{"job_pages" if kind == "jobs" else "artifact_pages": bad})
                bad = pages(records, kind)
                bad[0]["body"][kind].append(copy.deepcopy(records[0]))
                self.reject(**{"job_pages" if kind == "jobs" else "artifact_pages": bad})

    def test_each_managed_job_status_must_be_completed_success(self):
        original = copy.deepcopy(self.jobs)
        for status, conclusion in (("completed", "cancelled"), ("completed", "skipped"),
                                   ("completed", "failure"), ("completed", "neutral"),
                                   ("completed", "timed_out"), ("completed", None),
                                   ("queued", None), ("in_progress", "success")):
            with self.subTest(status=status, conclusion=conclusion):
                self.jobs = copy.deepcopy(original)
                self.jobs[0].update(status=status, conclusion=conclusion)
                self.reject()

    def test_job_run_identity_urls_head_and_optional_attempt_are_bound(self):
        original = copy.deepcopy(self.jobs)
        bad_values = {"run_id": (4322, True, "4321"), "head_sha": ("8" * 40, "1" * 40),
                      "run_url": (ROOT + "/runs/4322",), "url": (ROOT + "/jobs/102",),
                      "run_attempt": (2, True, "3")}
        for key, values in bad_values.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    self.jobs = copy.deepcopy(original)
                    self.jobs[0][key] = value
                    self.reject()
        self.jobs = copy.deepcopy(original)
        for row in self.jobs:
            row["run_attempt"] = 3
        self.assertTrue(self.audit()["complete"])

    def test_missing_extra_or_duplicate_managed_job_is_not_success(self):
        original = copy.deepcopy(self.jobs)
        for replacement in (original[:1], original + [job(103, "mimas-panel-group-north")],
                            original + [job(103, "mimas-panel-group-foreign")]):
            with self.subTest(replacement=replacement):
                self.jobs = copy.deepcopy(replacement)
                self.reject()

    def test_old_attempt_artifacts_may_be_listed_but_cannot_complete_current(self):
        old = artifact(301, "mimas-panel-receipt-4321-2-north")
        self.artifacts.append(old)
        self.assertTrue(self.audit()["complete"])
        self.artifacts = [a for a in self.artifacts if a["id"] != 201]
        self.reject()
        self.downloads[0]["artifact_id"] = 301
        self.reject()

    def test_old_attempt_download_is_rejected_even_when_all_current_artifacts_exist(self):
        self.artifacts.append(artifact(301, "mimas-panel-receipt-4321-2-north"))
        self.downloads.append(dict(self.downloads[0], artifact_id=301))
        self.reject()

    def test_duplicate_current_artifact_name_or_foreign_group_is_rejected(self):
        for name in ("mimas-panel-receipt-4321-3-north", "mimas-panel-receipt-4321-3-foreign"):
            with self.subTest(name=name):
                self.artifacts = fixture()[2] + [artifact(301, name)]
                self.reject()

    def test_selected_artifact_requires_current_run_head_and_not_expired(self):
        original = copy.deepcopy(self.artifacts)
        alternatives = [("expired", True), ("expired", None), ("expired", 0),
                        ("workflow_run", {"id": 4322, "head_sha": API_SHA}),
                        ("workflow_run", {"id": True, "head_sha": API_SHA}),
                        ("workflow_run", {"id": 4321, "head_sha": "8" * 40}),
                        ("workflow_run", None)]
        for key, value in alternatives:
            with self.subTest(key=key, value=value):
                self.artifacts = copy.deepcopy(original)
                self.artifacts[0][key] = value
                self.reject()

    def test_downloads_require_distinct_selected_numeric_artifact_ids(self):
        original = copy.deepcopy(self.downloads)
        for bad in (original[:1], original + [original[0]], [],
                    [dict(original[0], artifact_id=202), original[1]],
                    [dict(original[0], artifact_id=True), original[1]],
                    [dict(original[0], artifact_id="201"), original[1]]):
            with self.subTest(downloads=bad):
                self.reject(downloads=copy.deepcopy(bad))

    def test_matrix_shared_output_or_last_writer_cannot_replace_individual_artifacts(self):
        self.reject(downloads={"receipt": copy.deepcopy(self.downloads[-1]["receipt"])})
        self.reject(downloads=[copy.deepcopy(self.downloads[-1])])
        # Last payload copied to both entries cannot claim the overwritten group.
        collision = copy.deepcopy(self.downloads)
        collision[0]["receipt"] = copy.deepcopy(collision[-1]["receipt"])
        self.reject(downloads=collision)

    def test_receipt_must_match_artifact_group_and_trusted_job_id(self):
        for key, value in (("group", "south"), ("job_id", 102), ("job_id", 999)):
            with self.subTest(key=key, value=value):
                bad = copy.deepcopy(self.downloads)
                bad[0]["receipt"][key] = value
                self.reject(downloads=bad)

    def test_receipt_logs_cannot_swap_group_assignments_or_omit_summary(self):
        original = copy.deepcopy(self.downloads)
        bad = copy.deepcopy(original)
        bad[0]["receipt"]["log"], bad[1]["receipt"]["log"] = bad[1]["receipt"]["log"], bad[0]["receipt"]["log"]
        self.reject(downloads=bad)
        bad = copy.deepcopy(original)
        bad[0]["receipt"]["log"] = "\n".join(bad[0]["receipt"]["log"].splitlines()[:-1])
        self.reject(downloads=bad)

    def test_independent_current_identity_cannot_be_replaced_by_consistent_old_claims(self):
        for field, value in (("run_attempt", 4), ("run_id", 4322), ("base_sha", "b" * 40),
                             ("tested_sha", "c" * 40), ("tested_tree_sha", "d" * 40),
                             ("repository", "foreign/project")):
            with self.subTest(field=field):
                self.reject(identity=dict(IDENTITY, **{field: value}))
        for event in ("push", "workflow_dispatch"):
            self.reject(identity=dict(IDENTITY, event=event))

    def test_invalid_api_head_or_different_independently_observed_head_cannot_pass(self):
        for value in (None, True, "A" * 40, "1" * 39, "8" * 40):
            with self.subTest(api_sha=value):
                self.reject(api_sha=value)

    def test_safe_result_contains_no_raw_records_logs_or_service_fields(self):
        self.jobs[0]["private-fixture-sentinel"] = "must not appear"
        self.artifacts[0]["private-fixture-sentinel"] = "must not appear"
        self.downloads[0]["receipt"]["log"] = "private-fixture-sentinel\n" + self.downloads[0]["receipt"]["log"]
        result = self.audit()
        self.assertTrue(result["complete"])
        self.assertNotIn("private-fixture-sentinel", json.dumps(result))

    def test_partition_to_metadata_to_receipt_entry_point_works_without_execution(self):
        for full in ("true", "false"):
            source = "CASES = " + repr([(n, "fixture", "unused", "inert", "inert", "Fixture") for n in NAMES])
            manifest = partition.expected_manifest(source)
            plan = partition.build_plan(manifest, copy.deepcopy(manifest), dict(PLANNER, full=full), IDENTITY, 3)
            _, jobs, artifacts, downloads = fixture(plan["groups"])
            for download in downloads:
                download["receipt"]["plan_sha256"] = plan["plan_sha256"]
            result = metadata.audit(plan, IDENTITY, API_SHA, pages(jobs, "jobs"), pages(artifacts, "artifacts"), downloads)
            self.assertTrue(result["complete"])
            self.assertEqual((result["groups"], result["expected"]), (3, 4))

    def test_cli_success_failure_and_invalid_json_remain_distinct_and_sanitized(self):
        with tempfile.TemporaryDirectory(prefix="mimas-metadata-independent-") as temporary:
            root = Path(temporary)
            data = {"plan": self.plan, "context": {"identity": IDENTITY, "api_head_sha": API_SHA},
                    "job_pages": pages(self.jobs, "jobs"), "artifact_pages": pages(self.artifacts, "artifacts"),
                    "downloads": self.downloads}
            paths = [root / (name + ".json") for name in data]
            for path, value in zip(paths, data.values()):
                path.write_text(json.dumps(value), encoding="utf-8")
            command = [sys.executable, str(Path(metadata.__file__).resolve()), *map(str, paths)]
            result = subprocess.run(command, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.jobs[0]["conclusion"] = "cancelled"
            paths[2].write_text(json.dumps(pages(self.jobs, "jobs")), encoding="utf-8")
            result = subprocess.run(command, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertFalse(json.loads(result.stdout)["complete"])
            for bad in ('{"private-fixture-sentinel": NaN}', '{"x": 1, "x": 2}', 'private-fixture-sentinel'):
                paths[2].write_text(bad, encoding="utf-8")
                result = subprocess.run(command, capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertNotIn("private-fixture-sentinel", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
