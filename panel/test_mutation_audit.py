"""Synthetic accounting tests: no Go, PostgreSQL, or mutations execute."""

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import mutation_audit as audit

SOURCE = '''CASES = [
    ("one", "p", "x", "a", "b", "TestOne"),
    ("two", "p", "y", "c", "d", "TestTwo"),
    ("three", "q", "z", "e", "f", "TestThree"),
]
'''


def log(*names):
    return "\n".join([*("CAUGHT " + n for n in names), f"{len(names)}/{len(names)} panel mutations caught"])


class Accounting(unittest.TestCase):
    def setUp(self):
        self.manifest = audit.plan(SOURCE)

    def check(self, *logs):
        return audit.audit(self.manifest, logs)

    def test_complete_single_log(self):
        self.assertTrue(self.check(log("one", "two", "three"))["complete"])

    def test_complete_disjoint_groups(self):
        self.assertTrue(self.check(log("one"), log("three", "two"))["complete"])

    def test_zero_cases_selected_still_needs_completed_runner(self):
        self.manifest = audit.plan(SOURCE, set())
        self.assertTrue(self.check(log())["complete"])
        self.assertFalse(self.check("")["complete"])
        self.assertFalse(self.check()["complete"])

    def test_partial_prefix_does_not_pass(self):
        result = self.check(log("one", "two"))
        self.assertFalse(result["complete"])
        self.assertEqual(result["missing"], ["three"])

    def test_repeated_case_cannot_replace_missing(self):
        result = self.check(log("one", "two", "two"))
        self.assertEqual(result["duplicates"], ["two"])
        self.assertFalse(result["complete"])

    def test_overlap_between_groups_fails(self):
        self.assertFalse(self.check(log("one", "two"), log("two", "three"))["complete"])

    def test_unknown_case_fails_even_with_every_planned_case(self):
        self.assertFalse(self.check(log("one", "two", "three", "other"))["complete"])

    def test_missing_or_duplicate_summary_fails(self):
        full = log("one", "two", "three")
        for bad in (full.rsplit("\n", 1)[0], full + "\n3/3 panel mutations caught"):
            self.assertFalse(self.check(bad)["complete"])

    def test_summary_is_not_evidence_for_missing_results(self):
        self.assertFalse(self.check("3/3 panel mutations caught")["complete"])

    def test_results_after_completion_summary_fail(self):
        self.assertFalse(self.check("3/3 panel mutations caught\nCAUGHT one\nCAUGHT two\nCAUGHT three")["complete"])

    def test_empty_source_and_non_object_manifest_fail(self):
        with self.assertRaises(ValueError):
            audit.plan("CASES = []")
        for value in ([], None, 1):
            with self.assertRaises(ValueError):
                audit.audit(value, [])

    def test_skipped_survived_and_invalid_fail(self):
        for outcome in ("SKIPPED (no database) other", "SURVIVED or invalid: other"):
            self.assertFalse(self.check(log("one", "two", "three") + "\n" + outcome)["complete"])

    def test_skip_summary_is_not_a_completed_success(self):
        self.assertFalse(self.check(log("one", "two", "three") + ", 1 skipped without a database")["complete"])

    def test_timestamped_actions_log(self):
        lines = log("one", "two", "three").splitlines()
        self.assertTrue(self.check("\n".join("2026-12-19T15:38:41.0890342Z " + s for s in lines))["complete"])

    def test_changed_selection_is_not_mistaken_for_all(self):
        self.manifest = audit.plan(SOURCE, {"two"})
        result = self.check("CAUGHT two\n1/1 panel mutations caught (selected 1 of 3 for the change)")
        self.assertTrue(result["complete"])
        self.assertEqual(result["scope"], "changed")
        self.assertFalse(self.check(log("one", "two", "three"))["complete"])

    def test_manifest_rejects_duplicate_unknown_or_invalid_names(self):
        for source, chosen in ((SOURCE.replace('"two"', '"one"'), None), (SOURCE, {"unknown"})):
            with self.assertRaises(ValueError):
                audit.plan(source, chosen)
        for change in ({"cases": ["one", "one"]}, {"cases": [None]}, {"source_count": 1},
                       {"scope": "maybe"}, {"source_sha256": "bad"}, {"version": 2}):
            with self.assertRaises(ValueError):
                audit.audit(dict(self.manifest, **change), [])

    def test_source_is_not_executed(self):
        manifest = audit.plan(SOURCE + '\nraise RuntimeError("must not execute")\n')
        self.assertEqual(manifest["cases"], ["one", "two", "three"])
        self.assertNotEqual(manifest["source_sha256"], self.manifest["source_sha256"])

    def test_cli_exit_codes_and_json(self):
        script = Path(audit.__file__)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest, results = root / "plan.json", root / "job.log"
            manifest.write_text(json.dumps(self.manifest))
            for names, code in ((("one", "two", "three"), 0), (("one",), 1)):
                results.write_text(log(*names))
                output = subprocess.run([sys.executable, str(script), "audit", str(manifest), str(results)],
                                        capture_output=True, text=True)
                self.assertEqual(output.returncode, code, output.stderr)
                self.assertEqual(json.loads(output.stdout)["complete"], code == 0)
            manifest.write_text("not json")
            output = subprocess.run([sys.executable, str(script), "audit", str(manifest), str(results)],
                                    capture_output=True, text=True)
            self.assertEqual(output.returncode, 2)
            self.assertNotIn("not json", output.stderr)


if __name__ == "__main__":
    unittest.main()
