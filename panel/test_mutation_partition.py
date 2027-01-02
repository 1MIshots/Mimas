"""Inert planner fixtures only: no Go, network, database or mutation execution."""

import copy
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import mutation_partition as partition
import mutation_receipts as receipts

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("partition_ci_changes", ROOT / ".github/ci/changes.py")
changes = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(changes)
SOURCE = "CASES = [('alpha',), ('beta',), ('gamma',), ('delta',), ('epsilon',)]\n"


def identity():
    return {"repository": "fixture/project", "event": "pull_request", "head_sha": "1" * 40,
            "base_sha": "2" * 40, "tested_sha": "3" * 40, "tested_tree_sha": "4" * 40,
            "run_id": 100, "run_attempt": 2}


def planner(full="false", mutations="all", panel="true"):
    return {"full": full, "panel": panel, "mutations": mutations,
            "docs": "true", "ui": "false", "reason": "inert fixture", "go_packages": ""}


def manifest(chosen=None):
    return partition.expected_manifest(SOURCE, chosen)


class Partition(unittest.TestCase):
    def test_exact_balanced_contiguous_source_order(self):
        self.assertEqual(partition.split_manifest(manifest(), 2), {
            "group-001": ["alpha", "beta", "gamma"], "group-002": ["delta", "epsilon"]})

    def test_default_is_one_group_not_unrequested_parallelism(self):
        self.assertEqual(partition.split_manifest(manifest()), {"group-001": manifest()["cases"]})

    def test_count_is_bounded_by_inventory_and_requested_limit(self):
        for size in (0, 1, 2, 5, 127, 128, 129, 257):
            value = dict(manifest([]), cases=["case-%03d" % n for n in range(size)], source_count=max(1, size))
            for limit in (1, 2, 3, 64, 128):
                with self.subTest(size=size, limit=limit):
                    groups = partition.split_manifest(value, limit)
                    lengths = list(map(len, groups.values()))
                    self.assertEqual(len(groups), min(size, limit) if size else 1)
                    self.assertEqual([n for group in groups.values() for n in group], value["cases"])
                    self.assertLessEqual(max(lengths) - min(lengths), 1)
                    self.assertTrue(all(lengths) if size else lengths == [0])

    def test_bad_limit_rejected_at_every_entrypoint(self):
        for limit in (True, False, 0, -1, 129, 1.0, "2", None):
            for call in (lambda: partition.split_manifest(manifest(), limit),
                         lambda: partition.build_plan(manifest(), manifest(), planner(), identity(), limit),
                         lambda: partition.dispatch("push", None, None, planner("true"), max_groups=limit)):
                with self.subTest(limit=limit), self.assertRaises(ValueError):
                    call()

    def test_repeated_builds_have_identical_groups_and_digest(self):
        first = partition.build_plan(manifest(), manifest(), planner(), identity(), 3)
        second = partition.build_plan(manifest(), manifest(), planner(), identity(), 3)
        self.assertEqual(first, second)
        receipts.validate_plan(first)

    def test_candidate_cannot_change_any_expected_manifest_field(self):
        for field, value in (("source_sha256", "0" * 64), ("scope", "changed"),
                             ("source_count", 6), ("cases", ["epsilon", "delta", "gamma", "beta", "alpha"])):
            with self.subTest(field=field), self.assertRaises(ValueError):
                partition.build_plan(dict(manifest(), **{field: value}), manifest(), planner(), identity(), 2)

    def test_candidate_self_consistent_narrowing_cannot_replace_expected(self):
        with self.assertRaises(ValueError):
            partition.build_plan(manifest(["alpha"]), manifest(), planner(mutations="changed"), identity())

    def test_manifest_validation_runs_before_partition(self):
        for value in (None, {}, dict(manifest(), version=True), dict(manifest(), cases=["alpha", "alpha"]),
                      dict(manifest(), cases=["bad\nname"]), dict(manifest(), extra=1)):
            with self.subTest(value=value), self.assertRaises(ValueError):
                partition.split_manifest(value)

    def test_input_mutation_cannot_change_returned_groups_or_plan(self):
        original = manifest()
        p = planner()
        who = identity()
        made = partition.build_plan(original, copy.deepcopy(original), p, who, 2)
        original["cases"].append("wrong")
        p["ui"] = "true"
        who["run_attempt"] = 3
        self.assertEqual(made["manifest"], manifest())
        self.assertEqual(made["planner"], planner())
        self.assertEqual(made["identity"], identity())

    def test_both_real_pr_planner_all_modes_remain_all(self):
        for path, full in ((".github/ci/a.py", "true"), ("panel/migrations/fixture.sql", "false")):
            with self.subTest(path=path):
                p = changes.classify([("M", path)], exists=lambda _: True)
                self.assertEqual((p["full"], p["mutations"]), (full, "all"))
                value = partition.dispatch("pull_request", manifest(), manifest(), p, identity(), 2)
                self.assertEqual(value["path"], "grouped-pr")
                self.assertEqual(value["planner"], p)
                self.assertEqual(value["plan"]["manifest"]["cases"], manifest()["cases"])
                with self.assertRaises(ValueError):
                    partition.dispatch("pull_request", manifest(["alpha"]), manifest(["alpha"]), p, identity())

    def test_changed_selection_is_ordered_by_catalog_not_selection_order(self):
        chosen = manifest(["epsilon", "beta"])
        made = partition.build_plan(chosen, chosen, planner(mutations="changed"), identity(), 2)
        self.assertEqual(made["groups"], {"group-001": ["beta"], "group-002": ["epsilon"]})

    def test_changed_selector_conservative_fallback_can_keep_all(self):
        made = partition.build_plan(manifest(), manifest(), planner(mutations="changed"), identity(), 2)
        self.assertEqual(made["manifest"]["scope"], "all")
        self.assertEqual(made["manifest"]["cases"], manifest()["cases"])

    def test_empty_changed_is_completion_group_not_skip(self):
        empty = manifest([])
        route = partition.dispatch("pull_request", empty, empty, planner(mutations="changed"), identity(), 128)
        self.assertEqual(route["path"], "grouped-pr")
        made = route["plan"]
        self.assertEqual(made["groups"], {"group-001": []})
        self.assertFalse(receipts.audit(made, [], [], identity())["complete"])
        job = {"job_id": 1, "group": "group-001", "identity": identity(),
               "status": "completed", "conclusion": "success"}
        receipt = {"version": 1, "plan_sha256": made["plan_sha256"], "identity": identity(),
                   "group": "group-001", "job_id": 1, "log": "0/0 panel mutations caught (selected 0 of 5 for the change)"}
        self.assertTrue(receipts.audit(made, [receipt], [job], identity())["complete"])
        job["conclusion"] = "skipped"
        self.assertFalse(receipts.audit(made, [receipt], [job], identity())["complete"])

    def test_docs_only_preserves_unrelated_flags_and_planned_panel_skip(self):
        p = changes.classify([("M", "docs/fixture.md")], exists=lambda _: True)
        route = partition.dispatch("pull_request", None, None, p)
        self.assertEqual(route, {"version": 1, "path": "planned-skip", "planner": p, "plan": None})
        self.assertEqual(p["docs"], "true")
        self.assertEqual(p["panel"], "false")

    def test_no_pr_identity_is_fabricated_for_other_workflow_triggers(self):
        for event, ref in (("push", "refs/heads/main"), ("push", "refs/tags/v1.0.0"),
                           ("workflow_dispatch", "refs/heads/main"), ("unknown", "refs/heads/fixture")):
            with self.subTest(event=event, ref=ref):
                p = changes.plan_for_event(event, ref, "", "", exists=lambda _: True)
                route = partition.dispatch(event, None, None, p, max_groups=128)
                self.assertEqual(route, {"version": 1, "path": "legacy-all", "planner": p, "plan": None})
                with self.assertRaises(ValueError):
                    partition.dispatch(event, manifest(), manifest(), p, identity())

    def test_non_pr_path_never_silently_accepts_narrow_planner(self):
        for p in (planner("false"), planner(mutations="changed"), planner(panel="false")):
            with self.assertRaises(ValueError):
                partition.dispatch("push", None, None, p)

    def test_invalid_planners_and_event_fail_not_skip(self):
        for p in (None, {}, dict(planner(), full=True), dict(planner(), mutations="none"),
                  dict(planner(), full="true", mutations="changed"), dict(planner(), extra=1)):
            with self.subTest(p=p), self.assertRaises(ValueError):
                partition.dispatch("pull_request", None, None, p)
        for event in (None, "", True):
            with self.assertRaises(ValueError):
                partition.dispatch(event, None, None, planner("true"))

    def test_planned_skip_refuses_grouped_inputs(self):
        p = planner(mutations="changed", panel="false")
        for m, expected, who in ((manifest(), None, None), (None, manifest(), None), (None, None, identity())):
            with self.assertRaises(ValueError):
                partition.dispatch("pull_request", m, expected, p, who)

    def test_expected_source_is_never_imported_or_executed(self):
        source = SOURCE + "\nraise RuntimeError('not executed')\n"
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("no process")):
            value = partition.expected_manifest(source)
            self.assertEqual(value["cases"], manifest()["cases"])
            self.assertNotEqual(value["source_sha256"], manifest()["source_sha256"])

    def test_expected_source_rejects_empty_unknown_or_repeated_cases(self):
        for source, chosen in (("CASES=[]", None), (SOURCE, ["missing"]),
                               ("CASES=[('repeat',), ('repeat',)]", None)):
            with self.assertRaises(ValueError):
                partition.expected_manifest(source, chosen)

    def test_split_results_satisfy_existing_exact_receipt_audit(self):
        made = partition.build_plan(manifest(), manifest(), planner(), identity(), 3)
        jobs, items = [], []
        for n, (group, names) in enumerate(made["groups"].items(), 1):
            jobs.append({"job_id": n, "group": group, "identity": identity(),
                         "status": "completed", "conclusion": "success"})
            items.append({"version": 1, "plan_sha256": made["plan_sha256"], "identity": identity(),
                          "group": group, "job_id": n,
                          "log": "\n".join([*("CAUGHT " + name for name in names),
                                                f"{len(names)}/{len(names)} panel mutations caught"])})
        self.assertTrue(receipts.audit(made, items, jobs, identity())["complete"])
        items[0]["log"], items[1]["log"] = items[1]["log"], items[0]["log"]
        self.assertFalse(receipts.audit(made, items, jobs, identity())["complete"])


class CLI(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mimas-partition-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.write("planner", planner())
        self.write("manifest", manifest())
        self.write("identity", identity())
        self.write("selection", None)
        (self.root / "source").write_text(SOURCE, encoding="utf-8")

    def write(self, name, value):
        (self.root / name).write_text(json.dumps(value), encoding="utf-8")

    def run_cli(self, *args):
        return subprocess.run([sys.executable, partition.__file__, "--event", "pull_request",
                               "--planner", str(self.root / "planner"), *args], capture_output=True,
                              text=True, timeout=10)

    def active_args(self):
        return [v for name in ("manifest", "source", "identity") for v in ("--" + name, str(self.root / name))]

    def test_cli_builds_source_verified_candidate_plan(self):
        result = self.run_cli(*self.active_args(), "--max-groups", "2")
        self.assertEqual(result.returncode, 0, result.stderr)
        value = json.loads(result.stdout)
        self.assertEqual(value["path"], "grouped-pr")
        self.assertEqual(len(value["plan"]["groups"]), 2)
        receipts.validate_plan(value["plan"])

    def test_cli_changed_requires_explicit_selection_and_accepts_null_fallback(self):
        self.write("planner", planner(mutations="changed"))
        self.assertEqual(self.run_cli(*self.active_args()).returncode, 2)
        result = self.run_cli(*self.active_args(), "--selection", str(self.root / "selection"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["plan"]["manifest"]["scope"], "all")

    def test_cli_changed_uses_explicit_empty_selection(self):
        self.write("planner", planner(mutations="changed"))
        self.write("manifest", manifest([]))
        self.write("selection", [])
        result = self.run_cli(*self.active_args(), "--selection", str(self.root / "selection"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["plan"]["groups"], {"group-001": []})

    def test_cli_all_cannot_consume_a_narrowing_selection(self):
        self.write("selection", ["alpha"])
        result = self.run_cli(*self.active_args(), "--selection", str(self.root / "selection"))
        self.assertEqual(result.returncode, 2)
        self.assertEqual(result.stdout, "")

    def test_cli_requires_manifest_source_identity_for_grouped_path(self):
        for omitted in ("manifest", "source", "identity"):
            args = [v for name in ("manifest", "source", "identity") if name != omitted
                    for v in ("--" + name, str(self.root / name))]
            self.assertEqual(self.run_cli(*args).returncode, 2)

    def test_cli_source_digest_mismatch_fails_without_echoing_input(self):
        secret = "PRIVATE-INPUT-MUST-NOT-BE-ECHOED"
        (self.root / "source").write_text(SOURCE + "# " + secret, encoding="utf-8")
        result = self.run_cli(*self.active_args())
        self.assertEqual(result.returncode, 2)
        self.assertNotIn(secret, result.stderr + result.stdout)
        self.assertNotIn(str(self.root), result.stderr)

    def test_cli_duplicate_json_keys_and_invalid_selection_fail_closed(self):
        (self.root / "planner").write_text('{"panel":"false","panel":"true"}', encoding="utf-8")
        self.assertEqual(self.run_cli().returncode, 2)
        self.write("planner", planner(mutations="changed"))
        for selection in (["alpha", "alpha"], {"alpha": True}, 0, [True], ["missing"]):
            self.write("selection", selection)
            self.assertEqual(self.run_cli(*self.active_args(), "--selection", str(self.root / "selection")).returncode, 2)

    def test_cli_nonpr_and_panel_skip_use_no_candidate_inputs(self):
        self.write("planner", planner("true"))
        result = self.run_cli("--event", "push")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["path"], "legacy-all")
        self.assertEqual(self.run_cli("--event", "push", *self.active_args()).returncode, 2)
        self.write("planner", planner(mutations="changed", panel="false"))
        result = self.run_cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["path"], "planned-skip")
        self.assertEqual(self.run_cli(*self.active_args()).returncode, 2)


if __name__ == "__main__":
    unittest.main()
