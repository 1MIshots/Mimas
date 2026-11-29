"""Weaken readv cost evidence guards only in disposable copies."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
CASES = [
    ("counted path forbids splice", "return counted > 0 and splice == 0", "return counted > 0",
     "CopyPathTests.test_counted_path_requires_counted_markers_and_no_splice"),
    ("splice path forbids counted", "return splice > 0 and counted == 0", "return splice > 0",
     "CopyPathTests.test_splice_path_requires_splice_markers_and_no_counted"),
    ("no markers is no evidence", "return splice > 0 and counted == 0", "return counted == 0",
     "CopyPathTests.test_splice_path_requires_splice_markers_and_no_counted"),
    ("exact transfer size", "or moved_bytes != expected_bytes", "or moved_bytes > expected_bytes",
     "MetricTests.test_partial_transfer_or_invalid_time_is_not_a_measurement"),
    ("counter covers payload", "return exact_nonnegative(counter) and counter >= payload_bytes",
     "return exact_nonnegative(counter)", "MetricTests.test_counters_must_cover_the_payload_or_be_absent"),
    ("disabled stats have no counter", "return counter is None", "return True",
     "MetricTests.test_counters_must_cover_the_payload_or_be_absent"),
    ("failed trial blocks summary", 'if key not in groups or item.get("passed") is not True:', "if key not in groups:",
     "SummaryTests.test_incomplete_or_failed_series_has_no_summary"),
    ("both CPU fields", "for raw in fields[11:13]:", "for raw in fields[11:12]:",
     "ProcStatTests.test_utime_plus_stime_after_the_last_parenthesis"),
    ("comm ends at the last parenthesis", 'end = stat_text.rfind(")")', 'end = stat_text.find(")")',
     "ProcStatTests.test_utime_plus_stime_after_the_last_parenthesis"),
    ("stats removed when disabled", 'config.pop("stats", None)', "pass",
     "ConfigTests.test_disabled_stats_remove_every_user_counter_source"),
]


def run(directory, test):
    return subprocess.run([sys.executable, "-B", "-m", "unittest", "test_readv_cost_tools." + test],
                          cwd=directory, capture_output=True, text=True, timeout=15)


def main():
    source = (ROOT / "readv_cost_tools.py").read_text()
    for name, anchor, _, _ in CASES:
        if source.count(anchor) != 1:
            raise SystemExit("nonunique readv cost mutation anchor: " + name)
    for name, anchor, replacement, test in CASES:
        with tempfile.TemporaryDirectory(prefix="mimas-readv-mutation-") as directory:
            target = Path(directory)
            shutil.copyfile(ROOT / "test_readv_cost_tools.py", target / "test_readv_cost_tools.py")
            path = target / "readv_cost_tools.py"
            path.write_text(source)
            baseline = run(target, test)
            if baseline.returncode:
                raise SystemExit("baseline failed: " + name + "\n" + baseline.stdout + baseline.stderr)
            path.write_text(source.replace(anchor, replacement))
            mutated = run(target, test)
            output = mutated.stdout + mutated.stderr
            if mutated.returncode == 0 or "FAIL:" not in output or "ERROR:" in output:
                raise SystemExit("SURVIVED or invalid: " + name + "\n" + output)
            print("CAUGHT " + name, flush=True)


if __name__ == "__main__":
    main()
