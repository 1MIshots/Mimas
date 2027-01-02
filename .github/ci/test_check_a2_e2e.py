import io
import json
import unittest

from check_a2_e2e import PACKAGE, REQUIRED, check


def event(action, test=None, package=PACKAGE, **fields):
    value = {"Action": action, "Package": package, **fields}
    if test is not None:
        value["Test"] = test
    return json.dumps(value) + "\n"


def suite(result="pass"):
    lifecycle, restore = REQUIRED
    return [
        event("start"),
        event("run", lifecycle),
        event("pass", lifecycle),
        event("run", "TestOptional"),
        event("skip", "TestOptional"),
        event("run", restore),
        event(result, restore),
        event("pass"),
    ]


class A2E2E(unittest.TestCase):
    def check(self, lines):
        return check(lines, io.StringIO())

    def test_passes_complete_run_and_renders_go_output(self):
        output = io.StringIO()
        lines = suite()
        lines.insert(-1, event("output", Output="PASS\nok  \tpanel/e2e\n"))
        self.assertEqual(check(lines, output), [])
        self.assertEqual(output.getvalue(), "PASS\nok  \tpanel/e2e\n")

    def test_cannot_pass_when_a_required_test_is_skipped_or_failed(self):
        for result in ("skip", "fail"):
            with self.subTest(result=result):
                self.assertIn(f"{REQUIRED[1]}: expected run then pass, got ['run', '{result}']",
                              self.check(suite(result)))

    def test_cannot_pass_without_exact_named_test_in_target_package(self):
        for renamed, package in (("TestRenamed", PACKAGE), (REQUIRED[1] + "/subtest", PACKAGE),
                                 (REQUIRED[1], "other/package")):
            with self.subTest(renamed=renamed, package=package):
                lines = suite()
                lines[5:7] = [event(action, renamed, package) for action in ("run", "pass")]
                self.assertIn(f"{REQUIRED[1]}: expected run then pass, got []", self.check(lines))

    def test_cannot_pass_without_complete_package_result(self):
        lines = suite()
        for incomplete in (lines[:-1], lines[1:], [*lines[:-1], event("fail")], lines[:-1] + [lines[-1].rstrip()]):
            with self.subTest(incomplete=incomplete):
                self.assertTrue(any("passing package run" in problem for problem in self.check(incomplete)))

    def test_cannot_pass_with_partial_or_invalid_json(self):
        self.assertIn("invalid or incomplete go test JSON on line 9", self.check(suite() + ['{"Action":']))

    def test_cannot_pass_when_package_finishes_before_a_test(self):
        lines = suite()
        lines[-1], lines[-2] = lines[-2], lines[-1]
        self.assertTrue(any("passing package run" in problem for problem in self.check(lines)))

    def test_test_pass_without_run_is_not_enough(self):
        lines = suite()
        del lines[5]
        self.assertIn(f"{REQUIRED[1]}: expected run then pass, got ['pass']", self.check(lines))


if __name__ == "__main__":
    unittest.main()
