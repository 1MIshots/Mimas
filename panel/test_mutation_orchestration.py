"""Harmless local rehearsal fixtures; no case source, network, DB or Actions run."""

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

KEYS = ("docs", "lint", "go", "panel", "xray", "nginx", "restore", "shell", "channel", "journal", "ui")
JOBS = dict(docs="docs", lint="lint", go="go", panel="panel", nginx="nginx", restore="restore", shell="shell", ui="ui")
JOBS["xray-selective"] = "xray"


class Rehearsal(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="mimas-orchestration-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "checkout"
        self.root.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "inert fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.root / "panel").mkdir()
        (self.root / "panel/mutation_check.py").write_text(
            "CASES=[('amber',), ('blue',), ('cyan',), ('denim',)]\nraise AssertionError('data only, never executed')\n")
        self.git("add", "."); self.git("commit", "-qm", "base")
        base = self.git("rev-parse", "HEAD")
        (self.root / "readme").write_text("inert head")
        self.git("add", "."); self.git("commit", "-qm", "head")
        head = self.git("rev-parse", "HEAD")
        self.identity = dict(repository="fixture/project", event="pull_request", run_id=51,
                             run_attempt=3, base_sha=base, head_sha=head, tested_sha=head,
                             tested_tree_sha=self.git("rev-parse", "HEAD^{tree}"))
        self.context = dict(event="pull_request", identity=self.identity,
                            api_head_sha="a"*40, checkout_mode="head")
        self.planner = dict.fromkeys(KEYS, "false")
        self.planner.update(full="false", panel="true", mutations="all", reason="synthetic fixture")
        self.selector = None
        self.build()

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, capture_output=True,
                              text=True, check=True, timeout=10).stdout.strip()

    def needs(self, planner, grouped=True):
        value = {"changes": {"result": "success", "outputs": copy.deepcopy(planner)}}
        for job, key in JOBS.items():
            value[job] = {"result": "success" if planner[key] == "true" else "skipped"}
        if grouped: value["panel"] = {"result": "local-groups"}
        return value

    def build(self):
        self.plan = collector.prepare(self.root, self.context, self.planner, self.selector, 2)["plan"]
        self.assignments, rows = [], []
        for index, name in enumerate(("baseline", *self.plan["groups"]), 1):
            self.assignments.append(dict(name=name, job_id=100+index,
                                         workspace="workspace-"+str(index), database="db-"+str(index)))
            names = orchestration.BASELINE_CHECKS if name == "baseline" else self.plan["groups"][name]
            rows.append(dict(name=name, api_head_sha=self.context["api_head_sha"], outcome=dict(identity=copy.deepcopy(self.identity),
                            plan_sha256=self.plan["plan_sha256"], group=name, job_id=100+index,
                            status="completed", conclusion="success", exit_code=0,
                            results=[dict(case=label, status="success") for label in names]),
                            phases_ms=dict(setup=1, work=10*index, upload=2, cleanup=3)))
        self.fixture = dict(needs=self.needs(self.planner), observations=rows)

    def run_fixture(self, **kw):
        values = dict(root=self.root, context=self.context, planner=self.planner,
                      assignments=self.assignments, fixture=self.fixture, selector=self.selector, max_groups=2)
        values.update(kw)
        with mock.patch.object(socket, "create_connection", side_effect=AssertionError("no network")):
            return orchestration.rehearse(**values)

    def rejected(self, **kw):
        with self.assertRaisesRegex(ValueError, "^orchestration rehearsal refused fixture$"):
            self.run_fixture(**kw)

    def test_exact_baseline_plus_real_producer_zip_collector_roundtrip(self):
        with mock.patch.object(orchestration.producer, "produce", wraps=orchestration.producer.produce) as produce:
            with mock.patch.object(orchestration.transport, "collect", wraps=orchestration.transport.collect) as collect:
                value = self.run_fixture()
        self.assertTrue(value["rehearsal_complete"])
        self.assertTrue(value["audit"]["complete"])
        self.assertEqual(value["audit"]["expected"], 4)
        self.assertEqual(produce.call_count, 2)
        self.assertEqual(collect.call_count, 1)
        self.assertEqual(value["schedule"][0]["after"], [])
        self.assertEqual([row["after"] for row in value["schedule"][1:]], [["baseline"], ["baseline"]])

    def test_baseline_cannot_be_missing_duplicated_or_substituted(self):
        for rows in (self.fixture["observations"][1:], self.fixture["observations"]+[self.fixture["observations"][0]],
                     self.fixture["observations"][1:]+[self.fixture["observations"][1]]):
            with self.subTest(rows=len(rows)):
                self.rejected(fixture=dict(self.fixture, observations=rows))

    def test_baseline_refusal_happens_before_any_artifact_produced(self):
        for key, value in (("status", "queued"), ("status", "in_progress"), ("conclusion", "failure"),
                           ("conclusion", "cancelled"), ("conclusion", "skipped"), ("exit_code", 1)):
            fixture = copy.deepcopy(self.fixture); fixture["observations"][0]["outcome"][key] = value
            with self.subTest(key=key, value=value), mock.patch.object(orchestration.producer, "produce") as produce:
                self.rejected(fixture=fixture); produce.assert_not_called()

    def test_baseline_identity_plan_and_invocation_exact(self):
        for key, value in (("run_attempt", 2), ("run_id", 52), ("tested_tree_sha", "b"*40)):
            fixture=copy.deepcopy(self.fixture); fixture["observations"][0]["outcome"]["identity"][key]=value
            self.rejected(fixture=fixture)
        for key, value in (("job_id", 999), ("job_id", True), ("plan_sha256", "b"*64), ("group", "group-001")):
            fixture=copy.deepcopy(self.fixture); fixture["observations"][0]["outcome"][key]=value
            self.rejected(fixture=fixture)

    def test_baseline_api_head_independent_of_tested_commit(self):
        fixture=copy.deepcopy(self.fixture)
        fixture["observations"][0]["api_head_sha"]=self.identity["head_sha"]
        self.rejected(fixture=fixture)

    def test_baseline_three_exact_checks_not_just_success(self):
        original=self.fixture["observations"][0]["outcome"]["results"]
        for rows in ([], original[:-1], list(reversed(original)), original+[original[0]],
                     [original[0], original[0], original[2]],
                     [dict(original[0], status="skipped"), *original[1:]],
                     [dict(original[0], extra=True), *original[1:]]):
            fixture=copy.deepcopy(self.fixture); fixture["observations"][0]["outcome"]["results"]=rows
            self.rejected(fixture=fixture)

    def test_group_job_failure_cancel_missing_and_incomplete_results_refused(self):
        fixture=copy.deepcopy(self.fixture); fixture["observations"].pop(); self.rejected(fixture=fixture)
        for key, value in (("conclusion", "failure"), ("conclusion", "cancelled"), ("conclusion", "skipped"),
                           ("results", []), ("job_id", 999)):
            fixture=copy.deepcopy(self.fixture); fixture["observations"][1]["outcome"][key]=value
            self.rejected(fixture=fixture)

    def test_distinct_baseline_group_ids_workspaces_and_databases_required(self):
        for field in ("job_id", "workspace", "database", "name"):
            assignments=copy.deepcopy(self.assignments); assignments[1][field]=assignments[0][field]
            self.rejected(assignments=assignments)
        for field in ("workspace", "database"):
            for label in ("../escape", "/tmp/private", "UPPER", "db shared", ""):
                assignments=copy.deepcopy(self.assignments); assignments[0][field]=label
                self.rejected(assignments=assignments)
        self.rejected(assignments=self.assignments[1:])
        self.rejected(assignments=self.assignments+[self.assignments[0]])

    def test_fixture_cannot_narrow_trusted_planner(self):
        fixture=copy.deepcopy(self.fixture); fixture["needs"]["changes"]["outputs"]["panel"]="false"
        self.rejected(fixture=fixture)
        fixture=copy.deepcopy(self.fixture); fixture["needs"]["panel"]={"result":"success"}
        self.rejected(fixture=fixture)

    def test_original_verdict_still_rejects_unrelated_or_missing_job(self):
        for job, value in (("docs", "success"), ("ui", "failure"), ("changes", "cancelled")):
            fixture=copy.deepcopy(self.fixture); fixture["needs"][job]["result"]=value
            self.assertFalse(self.run_fixture(fixture=fixture)["rehearsal_complete"])
        fixture=copy.deepcopy(self.fixture); del fixture["needs"]["lint"]
        self.assertFalse(self.run_fixture(fixture=fixture)["rehearsal_complete"])
        fixture=copy.deepcopy(self.fixture); fixture["needs"]["surprise"]={"result":"success"}
        self.assertFalse(self.run_fixture(fixture=fixture)["rehearsal_complete"])

    def test_declared_durations_critical_path_and_total_are_different(self):
        value=self.run_fixture(); timing=value["declared_timing"]
        self.assertEqual(timing["critical_path_ms"], 16+36)
        self.assertEqual(timing["summed_runner_ms"], 16+26+36)
        self.assertEqual(set(timing["phases_ms"]["baseline"]), set(orchestration.PHASES))
        self.assertGreaterEqual(value["fixture_elapsed_seconds"], 0)
        for duration in (-1, 86_400_001, True, 1.5, "1"):
            fixture=copy.deepcopy(self.fixture); fixture["observations"][0]["phases_ms"]["work"]=duration
            self.rejected(fixture=fixture)

    def test_full_global_false_and_true_all_paths_keep_all_cases(self):
        for full in ("false", "true"):
            self.planner["full"]=full; self.build()
            self.assertEqual(self.run_fixture()["audit"]["expected"], 4)

    def test_changed_and_empty_and_fallback_require_baseline(self):
        self.planner["mutations"]="changed"
        for selected in (["blue", "denim"], [], None):
            self.selector=lambda _, chosen=selected: chosen
            self.build(); value=self.run_fixture()
            self.assertTrue(value["rehearsal_complete"])
            self.assertEqual(value["audit"]["expected"], 4 if selected is None else len(selected))
            self.rejected(fixture=dict(self.fixture, observations=self.fixture["observations"][1:]))

    def test_docs_only_skip_has_no_baseline_groups_or_false_audit(self):
        planner=dict(self.planner, panel="false", mutations="changed", docs="true")
        fixture=dict(needs=self.needs(planner, False), observations=[])
        value=self.run_fixture(context={"event":"pull_request"}, planner=planner,assignments=[],fixture=fixture)
        self.assertEqual(value["path"], "planned-skip"); self.assertTrue(value["rehearsal_complete"])
        self.assertIsNone(value["audit"]); self.assertIsNone(value["declared_timing"])
        self.assertEqual(value["schedule"], [])
        self.rejected(context={"event":"pull_request"}, planner=planner,assignments=self.assignments,fixture=fixture)

    def test_legacy_nonpr_preserves_strict_full_original_panel_success(self):
        planner=dict.fromkeys(KEYS,"true"); planner.update(full="true", mutations="all")
        for event in ("push", "workflow_dispatch"):
            fixture=dict(needs=self.needs(planner, False), observations=[])
            value=self.run_fixture(context={"event":event}, planner=planner,assignments=[],fixture=fixture)
            self.assertEqual(value["path"], "legacy-all"); self.assertTrue(value["rehearsal_complete"])
            self.assertIsNone(value["audit"])
            fixture["needs"]["panel"]["result"]="cancelled"
            self.assertFalse(self.run_fixture(context={"event":event},planner=planner,assignments=[],fixture=fixture)["rehearsal_complete"])
            self.rejected(context={"event":event},planner=dict(planner, mutations="changed"),assignments=[],fixture=fixture)

    def test_inputs_not_mutated_and_dirty_checkout_refused(self):
        before=copy.deepcopy((self.fixture,self.assignments,self.planner,self.context))
        self.run_fixture()
        self.assertEqual((self.fixture,self.assignments,self.planner,self.context), before)
        (self.root/"readme").write_text("dirty")
        self.rejected()

    def test_sanitized_error_and_exact_object_keys(self):
        for name in ("fixture", "assignment", "observation", "phase"):
            fixture=copy.deepcopy(self.fixture); assignments=copy.deepcopy(self.assignments)
            if name=="fixture": fixture["raw_secret_LOCAL_ONLY"]="raw_secret_LOCAL_ONLY"
            if name=="assignment": assignments[0]["extra"]="raw_secret_LOCAL_ONLY"
            if name=="observation": fixture["observations"][0]["extra"]="raw_secret_LOCAL_ONLY"
            if name=="phase": fixture["observations"][0]["phases_ms"]["extra"]="raw_secret_LOCAL_ONLY"
            self.rejected(fixture=fixture,assignments=assignments)

    def test_public_cli_success_refusal_and_unrelated_failure(self):
        folder=Path(self.tmp.name)
        args=[sys.executable,str(Path(orchestration.__file__)),"--checkout",str(self.root),"--max-groups","2"]
        for name,value in (("context",self.context),("planner",self.planner),("assignments",self.assignments),("fixture",self.fixture)):
            path=folder/(name+".json");path.write_text(json.dumps(value));args.extend(("--"+name,str(path)))
        result=subprocess.run(args,capture_output=True,text=True,timeout=30)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertTrue(json.loads(result.stdout)["rehearsal_complete"])
        fixture=copy.deepcopy(self.fixture);fixture["needs"]["ui"]["result"]="failure"
        (folder/"fixture.json").write_text(json.dumps(fixture))
        result=subprocess.run(args,capture_output=True,text=True,timeout=30)
        self.assertEqual(result.returncode,1);self.assertFalse(json.loads(result.stdout)["rehearsal_complete"])
        fixture["observations"][0]["outcome"]["conclusion"]="raw_secret_LOCAL_ONLY"
        (folder/"fixture.json").write_text(json.dumps(fixture))
        result=subprocess.run(args,capture_output=True,text=True,timeout=30)
        self.assertEqual(result.returncode,2);self.assertEqual(result.stdout,"")
        self.assertEqual(result.stderr,"orchestration rehearsal: invalid fixture\n")


if __name__ == "__main__": unittest.main()
