"""Independent local partition acceptance; names are inert synthetic data only."""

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
IDENTITY = {
    "repository": "fixture/project", "event": "pull_request",
    "head_sha": "1" * 40, "base_sha": "2" * 40,
    "tested_sha": "3" * 40, "tested_tree_sha": "4" * 40,
    "run_id": 4321, "run_attempt": 3,
}
NAMES = ["fixture delta", "fixture beta", "fixture γ", "fixture 00", "fixture last"]
SOURCE = "CASES = " + repr([(n, "fixture", "unused", "inert", "inert", "Fixture") for n in NAMES]) + "\n"


def load_ci(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / ".github/ci" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


changes = load_ci("changes")


def outputs(path="panel/internal/backup/plain.go"):
    return changes.classify([("M", path)], exists=lambda p: p == "web/package.json")


def envelope(names, mode="all", total=None):
    return {"version": 1, "source_sha256": "a" * 64, "scope": mode,
            "cases": list(names), "source_count": len(names) if total is None else total}


class IndependentPartitionScenarios(unittest.TestCase):
    def test_exact_once_balanced_ordered_groups_for_many_sizes(self):
        for size in (1, 2, 3, 5, 127, 128, 129, 260):
            for bound in (1, 2, 3, 7, 128):
                with self.subTest(size=size, bound=bound):
                    names = ["inert-%04d" % i for i in range(size)]
                    original = envelope(names)
                    groups = partition.split_manifest(original, bound)
                    self.assertEqual(list(groups), ["group-%03d" % i for i in range(1, min(size, bound) + 1)])
                    self.assertEqual(sum(groups.values(), []), names)
                    self.assertEqual(len(set(sum(groups.values(), []))), size)
                    widths = [len(g) for g in groups.values()]
                    self.assertTrue(all(widths))
                    self.assertLessEqual(max(widths) - min(widths), 1)
                    self.assertEqual(groups, partition.split_manifest(original, bound))
                    next(iter(groups.values())).append("local change")
                    self.assertEqual(original, envelope(names))

    def test_split_rejects_non_integer_or_out_of_range_bounds(self):
        for bad in (0, -1, 129, True, False, 2.0, "2", None):
            with self.subTest(bound=bad), self.assertRaises(ValueError):
                partition.split_manifest(envelope(NAMES), bad)

    def test_source_data_is_parsed_not_imported_or_executed(self):
        source = SOURCE + "\nraise RuntimeError('must never execute source')\n"
        with mock.patch("subprocess.run", side_effect=AssertionError("no process")):
            manifest = partition.expected_manifest(source)
        self.assertEqual(manifest["cases"], NAMES)
        self.assertEqual(manifest["scope"], "all")

    def test_manifest_and_selector_preserve_source_order_not_input_order(self):
        selected = partition.expected_manifest(SOURCE, [NAMES[4], NAMES[1]])
        self.assertEqual(selected["cases"], [NAMES[1], NAMES[4]])
        self.assertEqual(selected["source_count"], len(NAMES))
        self.assertEqual(selected["scope"], "changed")

    def test_unknown_selection_and_duplicate_source_names_fail(self):
        with self.assertRaises(ValueError):
            partition.expected_manifest(SOURCE, ["missing"])
        with self.assertRaises(ValueError):
            partition.expected_manifest(SOURCE.replace(repr(NAMES[4]), repr(NAMES[1])))

    def test_real_full_and_panel_shared_classifier_modes_keep_all_cases(self):
        for path, full in ((".github/ci/verdict.py", "true"), ("panel/migrations/fixture.sql", "false")):
            with self.subTest(full=full):
                planner = outputs(path)
                self.assertEqual((planner["full"], planner["mutations"]), (full, "all"))
                manifest = partition.expected_manifest(SOURCE)
                result = partition.dispatch("pull_request", manifest, copy.deepcopy(manifest), planner,
                                            copy.deepcopy(IDENTITY), max_groups=3)
                self.assertEqual(result["path"], "grouped-pr")
                self.assertEqual(result["planner"], planner)
                self.assertEqual(result["plan"]["planner"], planner)
                self.assertEqual(sum(result["plan"]["groups"].values(), []), NAMES)
                self.assertEqual(result["plan"]["manifest"]["scope"], "all")

    def test_all_mode_cannot_accept_self_consistent_narrowed_inventory(self):
        manifest = partition.expected_manifest(SOURCE, NAMES[:1])
        for full in ("true", "false"):
            with self.subTest(full=full), self.assertRaises(ValueError):
                partition.build_plan(manifest, copy.deepcopy(manifest),
                                     dict(outputs(), full=full, mutations="all"), IDENTITY, 3)

    def test_candidate_cannot_change_independent_manifest_fields(self):
        expected = partition.expected_manifest(SOURCE)
        alternatives = {
            "source_sha256": "b" * 64, "source_count": 99,
            "cases": list(reversed(NAMES)), "scope": "changed", "version": 2,
        }
        for key, value in alternatives.items():
            with self.subTest(key=key), self.assertRaises(ValueError):
                partition.build_plan(dict(expected, **{key: value}), expected,
                                     dict(outputs(), mutations="all"), IDENTITY, 2)

    def test_changed_selection_and_conservative_all_fallback_both_work(self):
        for chosen in ([NAMES[1], NAMES[4]], None):
            with self.subTest(chosen=chosen):
                manifest = partition.expected_manifest(SOURCE, chosen)
                plan = partition.build_plan(manifest, copy.deepcopy(manifest), outputs(), IDENTITY, 3)
                self.assertEqual(sum(plan["groups"].values(), []), NAMES if chosen is None else chosen)
                receipts.validate_plan(plan)

    def test_empty_changed_requires_explicit_completed_empty_job(self):
        manifest = partition.expected_manifest(SOURCE, [])
        plan = partition.build_plan(manifest, copy.deepcopy(manifest), outputs(), IDENTITY, 128)
        self.assertEqual(plan["groups"], {"group-001": []})
        self.assertFalse(receipts.audit(plan, [], [], IDENTITY)["complete"])
        receipt = {"version": 1, "plan_sha256": plan["plan_sha256"], "identity": IDENTITY,
                   "group": "group-001", "job_id": 101, "log": "0/0 panel mutations caught"}
        job = {"job_id": 101, "group": "group-001", "identity": IDENTITY,
               "status": "completed", "conclusion": "success"}
        self.assertTrue(receipts.audit(plan, [receipt], [job], IDENTITY)["complete"])

    def test_planned_skip_is_not_fabricated_empty_group_and_preserves_outputs(self):
        planner = outputs("docs/fixture.md")
        self.assertEqual(planner["panel"], "false")
        result = partition.dispatch("pull_request", None, None, planner)
        self.assertEqual(result, {"version": 1, "path": "planned-skip", "planner": planner, "plan": None})
        result["planner"]["docs"] = "false"
        self.assertEqual(planner["docs"], "true")
        for kw in ({"identity": IDENTITY}, {"manifest": envelope(NAMES)}, {"expected": envelope(NAMES)}):
            args = dict(event="pull_request", manifest=None, expected=None, planner=planner)
            args.update(kw)
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                partition.dispatch(**args)

    def test_main_tag_and_manual_events_retain_existing_strict_all_without_pr_identity(self):
        for event, ref in (("push", "refs/heads/main"), ("push", "refs/tags/v1.0"),
                           ("workflow_dispatch", "refs/heads/draft")):
            with self.subTest(event=event, ref=ref), mock.patch.object(changes, "git_changes", side_effect=AssertionError):
                planner = changes.plan_for_event(event, ref, None, None, exists=lambda p: True)
                self.assertEqual((planner["full"], planner["mutations"], planner["panel"]), ("true", "all", "true"))
                decision = partition.dispatch(event, None, None, planner)
                self.assertEqual(decision["path"], "legacy-all")
                self.assertIsNone(decision["plan"])
                self.assertEqual(decision["planner"], planner)
                with self.assertRaises(ValueError):
                    partition.dispatch(event, None, None, planner, IDENTITY)
                with self.assertRaises(ValueError):
                    partition.dispatch(event, None, None, outputs())

    def test_unknown_non_pr_event_conservatively_keeps_old_full_path(self):
        planner = changes.plan_for_event("fixture-event", "fixture-ref", None, None)
        self.assertEqual(partition.dispatch("fixture-event", None, None, planner)["path"], "legacy-all")

    def test_plan_detaches_input_identity_planner_expected_and_manifest(self):
        expected = partition.expected_manifest(SOURCE)
        manifest, planner, identity = copy.deepcopy(expected), outputs(), copy.deepcopy(IDENTITY)
        before = copy.deepcopy((manifest, expected, planner, identity))
        plan = partition.build_plan(manifest, expected, planner, identity, 2)
        for value in (manifest, expected):
            value["cases"].clear()
        planner["docs"] = "changed"
        identity["run_attempt"] = 999
        self.assertEqual((plan["manifest"], plan["planner"], plan["identity"]),
                         (before[1], before[2], before[3]))

    def test_cli_build_and_explicit_empty_selection_and_sanitized_errors(self):
        with tempfile.TemporaryDirectory(prefix="mimas-partition-independent-") as temporary:
            root = Path(temporary)
            script = str(Path(partition.__file__).resolve())
            source = root / "source.py"
            source.write_text(SOURCE + "\nraise RuntimeError('must never execute')\n", encoding="utf-8")
            paths = {n: root / (n + ".json") for n in ("planner", "manifest", "identity", "selection")}
            data = {"planner": outputs(), "manifest": partition.expected_manifest(source.read_text(), []),
                    "identity": IDENTITY, "selection": []}
            for name, value in data.items():
                paths[name].write_text(json.dumps(value), encoding="utf-8")
            command = [sys.executable, script, "--event", "pull_request", "--source", str(source), "--max-groups", "4"]
            for name, path in paths.items():
                command += ["--" + name, str(path)]
            result = subprocess.run(command, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["plan"]["groups"], {"group-001": []})
            without_selection = command[:-2]
            result = subprocess.run(without_selection, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 2, result.stderr)
            paths["selection"].write_text('{"private-fixture-sentinel": NaN}', encoding="utf-8")
            result = subprocess.run(command, capture_output=True, text=True, timeout=10)
            self.assertEqual(result.returncode, 2, result.stderr)
            self.assertNotIn("private-fixture-sentinel", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
