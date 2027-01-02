"""Independent local orchestration probes; only inert committed names as data.

No network, PostgreSQL, Go, production worker or mutation runner is used.
All observations are synthetic, not evidence of real CI execution.
"""

import copy
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import mutation_collect as collector
import mutation_orchestration as orchestration

SOURCE = "CASES=[('plain ash',),('plain birch',),('plain cedar',),('plain dogwood',)]\nraise AssertionError('data only, never executed')\n"
API_SHA = "9" * 40


class OrchestrationIndependent(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mimas-orchestration-independent-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "independent inert fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.root / "panel").mkdir()
        (self.root / "panel/mutation_check.py").write_text(SOURCE, encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "independent inert base")
        base = self.git("rev-parse", "HEAD")
        (self.root / "readme.txt").write_text("independent head\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "independent inert head")
        head = self.git("rev-parse", "HEAD")
        self.identity = dict(repository="inert/orchestration-review", event="pull_request",
                             base_sha=base, head_sha=head, tested_sha=head,
                             tested_tree_sha=self.git("rev-parse", "HEAD^{tree}"),
                             run_id=39107, run_attempt=4)
        self.context = dict(event="pull_request", identity=copy.deepcopy(self.identity),
                            api_head_sha=API_SHA, checkout_mode="head")
        self.planner = {key: "false" for key in (
            "docs", "lint", "go", "panel", "xray", "nginx", "restore", "shell",
            "channel", "journal", "ui")}
        self.planner.update(panel="true", full="false", mutations="all",
                            go_packages="", reason="independent inert rehearsal")
        self.selector = None
        self.plan = self.prepare()["plan"]

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True,
                              capture_output=True, text=True, timeout=10).stdout.strip()

    def prepare(self):
        return collector.prepare(self.root, self.context, self.planner,
                                 selector=self.selector, max_groups=2)

    def needs(self):
        keys = {"docs": "docs", "lint": "lint", "go": "go", "panel": "panel",
                "xray-selective": "xray", "nginx": "nginx", "restore": "restore",
                "shell": "shell", "ui": "ui"}
        return dict(changes={"result": "success", "outputs": copy.deepcopy(self.planner)},
                    **{job: {"result": "success" if self.planner[key] == "true" else "skipped"}
                       for job, key in keys.items()})

    def input_fixture(self):
        names = ["baseline", *self.plan["groups"]]
        assigned = [dict(name=name, job_id=17001+i,
                         workspace="ws-"+name, database="db-"+name)
                    for i, name in enumerate(names)]
        observations = []
        for i, name in enumerate(names):
            cases = ["postgresql", "TestA2Lifecycle", "TestRecoveryFromTheSameBackupTwice"] \
                    if name == "baseline" else self.plan["groups"][name]
            observations.append(dict(name=name, api_head_sha=API_SHA, outcome=dict(
                identity=copy.deepcopy(self.identity), plan_sha256=self.plan["plan_sha256"],
                group=name, job_id=17001+i, status="completed", conclusion="success", exit_code=0,
                results=[dict(case=case, status="success") for case in cases]),
                phases_ms=dict(setup=1, work=20+i*10, upload=2, cleanup=3)))
        needs = self.needs()
        needs["panel"] = {"result": "local-groups"}
        return assigned, dict(needs=needs, observations=observations)

    def invoke(self, assigned=None, fixture=None):
        defaults = self.input_fixture()
        with mock.patch.object(socket, "create_connection", side_effect=AssertionError("no network")):
            return orchestration.rehearse(self.root, self.context, self.planner,
                    defaults[0] if assigned is None else assigned,
                    defaults[1] if fixture is None else fixture,
                    selector=self.selector, max_groups=2)

    def refuse(self, assigned=None, fixture=None):
        with self.assertRaisesRegex(ValueError, "^orchestration rehearsal refused fixture$"):
            self.invoke(assigned, fixture)

    def test_existing_producer_and_byte_collector_are_both_used(self):
        with mock.patch.object(orchestration.producer, "produce", wraps=orchestration.producer.produce) as make, \
                mock.patch.object(orchestration.transport, "collect", wraps=orchestration.transport.collect) as collect:
            result = self.invoke()
        self.assertTrue(result["rehearsal_complete"], result)
        self.assertTrue(result["audit"]["complete"], result)
        self.assertEqual(make.call_count, 2)
        self.assertEqual(collect.call_count, 1)
        self.assertEqual(result["audit"]["expected"], 4)
        self.assertEqual([row["name"] for row in result["schedule"]],
                         ["baseline", "group-001", "group-002"])
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertIn("not authenticated", result["evidence"])

    def test_missing_baseline_cannot_be_covered_by_complete_groups(self):
        assigned, fixture = self.input_fixture()
        fixture["observations"] = fixture["observations"][1:]
        with mock.patch.object(orchestration.producer, "produce") as produce:
            self.refuse(assigned, fixture)
            produce.assert_not_called()

    def test_failed_cancelled_skipped_or_pending_baseline_stops_before_receipts(self):
        for status, conclusion, code in (("completed", "failure", 1),
                ("completed", "cancelled", 0), ("completed", "skipped", 0),
                ("queued", "success", 0), ("in_progress", "success", 0),
                ("completed", "success", True)):
            with self.subTest(status=status, conclusion=conclusion, code=code):
                assigned, fixture = self.input_fixture()
                fixture["observations"][0]["outcome"].update(
                    status=status, conclusion=conclusion, exit_code=code)
                with mock.patch.object(orchestration.producer, "produce") as produce:
                    self.refuse(assigned, fixture)
                    produce.assert_not_called()

    def test_baseline_requires_each_ordinary_check_once_and_in_order(self):
        for change in ("missing-pg", "missing-a2-first", "missing-a2-second", "duplicate", "reverse", "failure"):
            with self.subTest(change=change):
                assigned, fixture = self.input_fixture()
                rows = fixture["observations"][0]["outcome"]["results"]
                if change.startswith("missing"):
                    rows.pop({"missing-pg": 0, "missing-a2-first": 1, "missing-a2-second": 2}[change])
                elif change == "duplicate":
                    rows.append(copy.deepcopy(rows[0]))
                elif change == "reverse":
                    rows.reverse()
                else:
                    rows[1]["status"] = "failure"
                self.refuse(assigned, fixture)

    def test_baseline_identity_and_job_binding_are_exact(self):
        for field in ("run_id", "run_attempt", "head_sha", "tested_tree_sha"):
            with self.subTest(field=field):
                assigned, fixture = self.input_fixture()
                identity = fixture["observations"][0]["outcome"]["identity"]
                identity[field] = identity[field] + 1 if type(identity[field]) is int else "a" * 40
                self.refuse(assigned, fixture)
        for change in ("job", "group", "plan"):
            with self.subTest(change=change):
                assigned, fixture = self.input_fixture()
                outcome = fixture["observations"][0]["outcome"]
                outcome[{"job":"job_id", "group":"group", "plan":"plan_sha256"}[change]] = \
                    17002 if change == "job" else "foreign"
                self.refuse(assigned, fixture)

    def test_input_fixture_is_not_mutated_into_success(self):
        assigned, fixture = self.input_fixture()
        original = copy.deepcopy((assigned, fixture))
        result = self.invoke(assigned, fixture)
        self.assertTrue(result["rehearsal_complete"], result)
        self.assertEqual((assigned, fixture), original)
        self.assertEqual(fixture["needs"]["panel"], {"result":"local-groups"})

    def test_dirty_checkout_stops_before_production_of_receipts(self):
        (self.root/"readme.txt").write_text("dirty replacement\n", encoding="utf-8")
        with mock.patch.object(orchestration.producer, "produce") as produce:
            self.refuse()
            produce.assert_not_called()

    def test_real_collector_refuses_corrupted_producer_archive(self):
        real_producer = orchestration.producer.produce
        def damaged(*args, **kwargs):
            value = real_producer(*args, **kwargs)
            artifact = value["artifact"]
            artifact["zip"] = artifact["zip"][:-1] + bytes([artifact["zip"][-1] ^ 1])
            return value
        with mock.patch.object(orchestration.producer, "produce", side_effect=damaged):
            self.refuse()

    def test_baseline_and_groups_are_bound_to_independent_api_head(self):
        for index in (0, 1, 2):
            with self.subTest(index=index):
                assigned, fixture = self.input_fixture()
                fixture["observations"][index]["api_head_sha"] = "a" * 40
                self.refuse(assigned, fixture)

    def test_baseline_numeric_identity_types_do_not_alias_integers(self):
        for field in ("run_id", "run_attempt"):
            with self.subTest(field=field):
                assigned, fixture = self.input_fixture()
                identity = fixture["observations"][0]["outcome"]["identity"]
                identity[field] = float(identity[field])
                self.refuse(assigned, fixture)

    def test_duplicate_baseline_assignment_or_observation_refused(self):
        assigned, fixture = self.input_fixture()
        self.refuse(assigned+[copy.deepcopy(assigned[0])], fixture)
        fixture["observations"].append(copy.deepcopy(fixture["observations"][0]))
        self.refuse(assigned, fixture)
        assigned, fixture = self.input_fixture()
        assigned[1]["name"] = "baseline"
        self.refuse(assigned, fixture)

    def test_distinct_baseline_group_ids_workspaces_and_databases_required(self):
        for field in ("job_id", "workspace", "database"):
            with self.subTest(field=field):
                assigned, fixture = self.input_fixture()
                assigned[1][field] = assigned[0][field]
                self.refuse(assigned, fixture)
        for field in ("workspace", "database"):
            for label in ("../other", "/tmp/absolute", "with space", "", "UPPER", "a"*64):
                with self.subTest(field=field, label=label):
                    assigned, fixture = self.input_fixture()
                    assigned[1][field] = label
                    self.refuse(assigned, fixture)

    def test_missing_failed_cancelled_or_incomplete_group_refused(self):
        for change in ("missing", "failure", "cancelled", "skipped", "partial", "duplicate-case"):
            with self.subTest(change=change):
                assigned, fixture = self.input_fixture()
                if change == "missing":
                    fixture["observations"].pop()
                else:
                    outcome = fixture["observations"][-1]["outcome"]
                    if change in ("failure", "cancelled", "skipped"):
                        outcome["conclusion"] = change
                    elif change == "partial":
                        outcome["results"].pop()
                    else:
                        outcome["results"][1] = copy.deepcopy(outcome["results"][0])
                self.refuse(assigned, fixture)

    def test_fixture_cannot_narrow_trusted_planner(self):
        assigned, fixture = self.input_fixture()
        fixture["needs"]["changes"]["outputs"]["panel"] = "false"
        self.refuse(assigned, fixture)

    def test_unrelated_failed_or_unplanned_running_jobs_block_existing_verdict(self):
        for change in ("plan-failure", "unknown-job", "missing-job", "unplanned-runs"):
            with self.subTest(change=change):
                assigned, fixture = self.input_fixture()
                if change == "plan-failure":
                    fixture["needs"]["changes"]["result"] = "failure"
                elif change == "unknown-job":
                    fixture["needs"]["surprise"] = {"result":"success"}
                elif change == "missing-job":
                    del fixture["needs"]["ui"]
                else:
                    fixture["needs"]["ui"]["result"] = "success"
                result = self.invoke(assigned, fixture)
                self.assertFalse(result["rehearsal_complete"], result)
                self.assertTrue(result["audit"]["complete"], result)

    def test_active_panel_placeholder_is_not_an_external_success_claim(self):
        for panel in ({"result":"success"}, {"result":"skipped"}, {}, None):
            with self.subTest(panel=panel):
                assigned, fixture = self.input_fixture()
                fixture["needs"]["panel"] = panel
                self.refuse(assigned, fixture)

    def test_declared_timing_is_not_elapsed_or_summed_runner_time(self):
        result = self.invoke()
        timing = result["declared_timing"]
        # Serial mandatory baseline 26, then parallel groups 36 and 46.
        self.assertEqual(timing["critical_path_ms"], 72)
        self.assertEqual(timing["summed_runner_ms"], 108)
        self.assertIn("synthetic", timing["source"])
        self.assertIn("not Actions", timing["source"])
        self.assertEqual(set(timing["phases_ms"]["baseline"]), {"setup", "work", "upload", "cleanup"})
        self.assertGreaterEqual(result["fixture_elapsed_seconds"], 0)

    def test_invalid_phase_durations_refused(self):
        for key, value in (("setup", -1), ("work", 1.5), ("upload", True), ("cleanup", 86400001)):
            with self.subTest(key=key, value=value):
                assigned, fixture = self.input_fixture()
                fixture["observations"][0]["phases_ms"][key] = value
                self.refuse(assigned, fixture)

    def test_all_mode_keeps_full_catalog_with_either_full_flag(self):
        for full in ("false", "true"):
            with self.subTest(full=full):
                self.planner["full"] = full
                self.plan = self.prepare()["plan"]
                result = self.invoke()
                self.assertTrue(result["rehearsal_complete"], result)
                self.assertEqual(result["audit"]["expected"], 4)

    def test_changed_selection_and_empty_selection_keep_mandatory_baseline(self):
        self.planner["mutations"] = "changed"
        for names in (["plain cedar"], []):
            with self.subTest(names=names):
                self.selector = lambda _: names
                self.plan = self.prepare()["plan"]
                result = self.invoke()
                self.assertTrue(result["rehearsal_complete"], result)
                self.assertEqual(result["audit"]["expected"], len(names))
                self.assertEqual([row["name"] for row in result["schedule"]], ["baseline", "group-001"])

    def test_docs_only_skip_has_no_group_or_baseline_and_existing_verdict_applies(self):
        self.planner.update(panel="false", docs="true", mutations="changed")
        self.context = {"event":"pull_request"}
        fixture = dict(needs=self.needs(), observations=[])
        with mock.patch.object(orchestration.producer, "produce") as make:
            result = self.invoke([], fixture)
            self.assertTrue(result["rehearsal_complete"], result)
            self.assertEqual(result["path"], "planned-skip")
            self.assertEqual(result["schedule"], [])
            self.assertIsNone(result["audit"])
            make.assert_not_called()
        fixture["needs"]["docs"]["result"] = "failure"
        self.assertFalse(self.invoke([], fixture)["rehearsal_complete"])

    def test_nonpr_legacy_all_preserves_original_panel_result_and_no_pr_identity(self):
        self.planner.update(full="true", mutations="all")
        for event in ("push", "workflow_dispatch", "schedule"):
            with self.subTest(event=event):
                self.context = {"event":event}
                fixture = dict(needs=self.needs(), observations=[])
                with mock.patch.object(orchestration.producer, "produce") as make:
                    result = self.invoke([], fixture)
                    self.assertTrue(result["rehearsal_complete"], result)
                    self.assertEqual(result["path"], "legacy-all")
                    self.assertEqual(result["schedule"], [])
                    make.assert_not_called()
                for status in ("failure", "cancelled", "skipped"):
                    fixture["needs"]["panel"]["result"] = status
                    self.assertFalse(self.invoke([], fixture)["rehearsal_complete"])

    def test_public_cli_roundtrip_and_refusal_do_not_echo_canary(self):
        assigned, fixture = self.input_fixture()
        with tempfile.TemporaryDirectory(prefix="mimas-orchestration-cli-independent-") as temporary:
            directory = Path(temporary)
            for name, value in (("context",self.context), ("planner",self.planner),
                                ("assignments",assigned), ("fixture",fixture)):
                (directory / (name+".json")).write_text(json.dumps(value), encoding="utf-8")
            command = [sys.executable, str(Path(orchestration.__file__).resolve()),
                "--checkout", str(self.root), "--context", str(directory/"context.json"),
                "--planner", str(directory/"planner.json"), "--assignments", str(directory/"assignments.json"),
                "--fixture", str(directory/"fixture.json"), "--max-groups", "2"]
            result = subprocess.run(command, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(json.loads(result.stdout)["rehearsal_complete"])
            raw = (directory/"assignments.json").read_text()
            raw = raw.replace('"job_id": 17001', '"job_id": 17002, "job_id": 17001')
            (directory/"assignments.json").write_text(raw, encoding="utf-8")
            duplicate = subprocess.run(command, capture_output=True, text=True, timeout=20)
            self.assertEqual(duplicate.returncode, 2)
            self.assertEqual(duplicate.stdout, "")
            self.assertEqual(duplicate.stderr, "orchestration rehearsal: invalid fixture\n")
            (directory/"assignments.json").write_text(json.dumps(assigned), encoding="utf-8")
            fixture["observations"][0]["outcome"]["conclusion"] = "CANARY-do-not-echo"
            (directory/"fixture.json").write_text(json.dumps(fixture), encoding="utf-8")
            result = subprocess.run(command, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, "")
            self.assertEqual(result.stderr, "orchestration rehearsal: invalid fixture\n")


if __name__ == "__main__":
    unittest.main()
