"""Weaken accounting evidence guards only in disposable copies."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
CASES = [
    ("int64 precision", "value = int(value)", "value = int(float(value))", "test_int64_json_strings_remain_exact_above_float_precision"),
    ("exact integer type", "type(value) is not int or not", "not isinstance(value, (int, float)) or not", "test_negative_float_boolean_and_overflow_are_rejected"),
    ("signed counter range", "not 0 <= value <= 2**63 - 1", "False", "test_negative_float_boolean_and_overflow_are_rejected"),
    ("duplicate counters", "if key in result:", "if False:", "test_missing_and_duplicate_counter_cannot_be_reported_as_zero"),
    ("missing counter is not zero", "if set(result) != set(NAMES.values()):", "if False:", "test_missing_and_duplicate_counter_cannot_be_reported_as_zero"),
    ("late accounting invalidates evidence", 'for key in ("alice_uplink", "alice_downlink")', 'for key in ("alice_downlink",)', "test_any_late_addition_or_reset_invalidates_quiescence"),
    ("empty observation is not evidence", "bool(samples) and all(", "all(", "test_any_late_addition_or_reset_invalidates_quiescence"),
]


def run(directory, test):
    return subprocess.run([sys.executable, "-B", "-m", "unittest", "test_counter_tools.CounterTests." + test],
                          cwd=directory, capture_output=True, text=True, timeout=15)


def main():
    source = (ROOT / "counter_tools.py").read_text()
    for name, anchor, _, _ in CASES:
        if source.count(anchor) != 1:
            raise SystemExit("nonunique counter mutation anchor: " + name)
    for name, anchor, replacement, test in CASES:
        with tempfile.TemporaryDirectory(prefix="mimas-counter-mutation-") as directory:
            target = Path(directory)
            shutil.copyfile(ROOT / "test_counter_tools.py", target / "test_counter_tools.py")
            path = target / "counter_tools.py"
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
