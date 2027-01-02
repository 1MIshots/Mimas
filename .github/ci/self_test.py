"""Run the explicit, nonempty Panel Python tooling suites before planning jobs.

No Go, database or mutation runner is executed by this entry point. Keep the
manifest explicit: deleting or breaking an expected module must fail the step.
"""

from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
SUITES = (
    ("panel", (
        "test_mutation_select", "test_mutation_audit", "test_baseline_timing",
        "test_mutation_receipts", "test_receipt_contract_scenarios",
        "test_mutation_partition", "test_mutation_metadata",
        "test_mutation_partition_independent", "test_mutation_metadata_independent",
        "test_mutation_collect", "test_mutation_collect_independent",
        "test_mutation_transport", "test_mutation_transport_independent",
        "test_mutation_provider", "test_mutation_provider_independent",
        "test_mutation_producer", "test_mutation_producer_independent",
        "test_mutation_archive_digest", "test_mutation_digest_independent",
        "test_mutation_process_provider", "test_mutation_process_provider_independent",
        "test_mutation_orchestration", "test_mutation_orchestration_independent",
    )),
)


def load_suites(root=ROOT):
    """Require every named file and at least one test in each module."""
    suite = unittest.TestSuite()
    seen = set()
    for directory, modules in SUITES:
        location = root / directory
        sys.path.insert(0, str(location))
        for name in modules:
            if name in seen or not (location / (name + ".py")).is_file():
                raise ValueError("missing or repeated self-test module: " + name)
            seen.add(name)
            tests = unittest.defaultTestLoader.loadTestsFromName(name)
            module = sys.modules.get(name)
            if module is not None:
                origin = getattr(module, "__file__", None)
                if origin is None or Path(origin).resolve() != (location / (name + ".py")).resolve():
                    raise ValueError("unexpected self-test module origin: " + name)
            if tests.countTestCases() == 0:
                raise ValueError("empty self-test module: " + name)
            suite.addTests(tests)
    return suite


def main():
    try:
        suite = load_suites()
    except (OSError, ValueError) as error:
        print("CI self-test: " + str(error), file=sys.stderr)
        return 1
    # Import errors appear as unittest errors and preserve a nonzero exit.
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
