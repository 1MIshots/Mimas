"""Run the complete non-E2E Panel inventory, with schema alone.

Schema tests enumerate the cluster-wide role catalogue. Other packages create
and drop roles even when they use different databases. Keep schema's whole test
binary outside that package-level overlap; leave the separate E2E step alone.
"""

import os
import re
import subprocess
import sys


PANEL = "github.com/1mishots/mimas/panel"
SCHEMA = PANEL + "/internal/schema"
E2E = PANEL + "/e2e"
TEST_FLAGS = ("-race", "-count=1", "-v")


class InventoryError(ValueError):
    pass


def partition(output):
    """Validate successful `go list ./panel/...` output without losing rows."""
    # A final LF is normal. No trimming/splitting on arbitrary whitespace:
    # malformed or empty rows must not silently disappear from the inventory.
    rows = output.removesuffix("\n").split("\n")
    if not output or len(rows) != len(set(rows)):
        raise InventoryError("empty or duplicate Panel inventory")
    for row in rows:
        if not re.fullmatch(re.escape(PANEL) + r"(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)*", row):
            raise InventoryError("invalid Panel package")
    if SCHEMA not in rows or E2E not in rows:
        raise InventoryError("missing required Panel package")
    remaining = tuple(row for row in rows if row not in (SCHEMA, E2E))
    if not remaining:
        raise InventoryError("empty remaining Panel inventory")
    # The complete authoritative inventory has exactly these two partitions
    # and the one E2E package, which remains in its existing separate step.
    return (SCHEMA,), remaining


def main(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    if argv:
        print("Panel tests: no arguments are accepted", file=sys.stderr)
        return 1
    if (os.environ.get("MIMAS_TEST_DATABASE_REQUIRED") != "1"
            or not os.environ.get("MIMAS_TEST_DATABASE_URL", "").strip()):
        print("Panel tests: the required database configuration is missing", file=sys.stderr)
        return 1
    try:
        listed = subprocess.run(
            ["go", "list", "./panel/..."], stdout=subprocess.PIPE,
            text=True, encoding="utf-8", errors="strict", check=False,
        )
        if listed.returncode != 0:
            print("Panel tests: package listing failed", file=sys.stderr)
            return 1
        groups = partition(listed.stdout)
    except (OSError, UnicodeError, InventoryError):
        print("Panel tests: invalid or unavailable package inventory", file=sys.stderr)
        return 1
    failed = False
    for label, packages in zip(("schema alone", "remaining packages"), groups):
        print(f"Panel tests: {label} ({len(packages)} packages)", flush=True)
        try:
            result = subprocess.run(["go", "test", *TEST_FLAGS, *packages], check=False)
            if result.returncode < 0:
                # If only the Go parent was killed, a test child might still
                # exist. Do not start another partition in that uncertainty.
                print("Panel tests: Go test was interrupted", file=sys.stderr)
                return 1
            failed = failed or result.returncode != 0
        except OSError:
            print("Panel tests: Go test could not be started", file=sys.stderr)
            failed = True
        # Also run the other partition on failure for complete diagnostics.
        # subprocess.run waits for the Go command to exit before proceeding.
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
