"""Read-only planning and exact-once accounting for panel mutation job logs.

This does not execute cases or change CI. See MUTATION-RUNTIME-REPORT.md.
"""

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

import mutation_select

ROOT = Path(__file__).resolve().parents[1]
# Actions log downloads prefix each stdout line with an RFC3339 timestamp.
PREFIX = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z ")
SUMMARY = re.compile(r"^(\d+)/(\d+) panel mutations caught(?: \(selected \d+ of \d+ for the change\))?$")


def plan(source, chosen=None):
    """Read data, never import/execute mutation_check.py (which allocates cache)."""
    cases = mutation_select.cases_from_source(source)
    if not cases:
        raise ValueError("source contains no cases")
    names = [case[0] for case in cases]
    if len(names) != len(set(names)):
        raise ValueError("case names must be unique for log accounting")
    chosen = None if chosen is None else set(chosen)
    if chosen is not None and not chosen <= set(names):
        raise ValueError("selection contains an unknown case")
    selected = [name for name in names if chosen is None or name in chosen]
    return {"version": 1, "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
            "scope": "all" if chosen is None else "changed", "cases": selected,
            "source_count": len(cases)}


def audit(manifest, logs):
    """Count each planned case exactly once, including across candidate groups.

    Every supplied log must contain exactly one successful runner summary.
    A group is not trusted merely because the other groups finished. This is
    coverage accounting, not a replacement for job/Go exit-status checks.
    """
    if not isinstance(manifest, dict):
        raise ValueError("invalid manifest")
    if (manifest.get("version") != 1 or manifest.get("scope") not in ("all", "changed")
            or not isinstance(manifest.get("source_sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", manifest["source_sha256"])
            or type(manifest.get("source_count")) is not int
            or manifest["source_count"] < 1
            or not isinstance(manifest.get("cases"), list)
            or not all(isinstance(n, str) and n for n in manifest["cases"])):
        raise ValueError("invalid manifest")
    expected = manifest["cases"]
    if (len(expected) != len(set(expected)) or manifest["source_count"] < len(expected)
            or (manifest["scope"] == "all" and manifest["source_count"] != len(expected))):
        raise ValueError("inconsistent manifest")
    counts = dict.fromkeys(expected, 0)
    problems, group_counts = [], []
    if not logs:
        problems.append("no job logs supplied")
    for index, log in enumerate(logs, 1):
        found, summaries, bad = 0, [], False
        for raw in log.splitlines():
            line = PREFIX.sub("", raw).rstrip("\r")
            if line.startswith("CAUGHT "):
                if summaries:
                    problems.append(f"log {index}: result after completion summary")
                name = line[len("CAUGHT "):]
                found += 1
                if name not in counts:
                    problems.append(f"log {index}: unplanned case result")
                else:
                    counts[name] += 1
            elif line.startswith(("SURVIVED or invalid:", "SKIPPED (no database) ")):
                bad = True
            elif m := SUMMARY.fullmatch(line):
                summaries.append((int(m[1]), int(m[2])))
        group_counts.append(found)
        if bad:
            problems.append(f"log {index}: unsuccessful case result")
        if len(summaries) != 1 or summaries[0] != (found, found):
            problems.append(f"log {index}: missing or inconsistent completion summary")
    missing = [n for n in expected if counts[n] == 0]
    duplicates = [n for n in expected if counts[n] > 1]
    if missing:
        problems.append("planned cases missing")
    if duplicates:
        problems.append("planned cases repeated")
    return {"complete": not problems, "scope": manifest["scope"], "expected": len(expected),
            "caught_once": sum(n == 1 for n in counts.values()), "per_log": group_counts,
            "missing": missing, "duplicates": duplicates, "problems": problems}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("plan", help="print an immutable expected-name manifest; no mutations run")
    make.add_argument("--base", help="same explicit base as MIMAS_MUTATION_BASE; otherwise every case")
    check = commands.add_parser("audit", help="check downloaded job logs against a saved manifest")
    check.add_argument("manifest", type=Path)
    check.add_argument("logs", nargs="+", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "plan":
            source = (ROOT / "panel/mutation_check.py").read_text(encoding="utf-8")
            chosen = None
            if args.base:
                cases = mutation_select.cases_from_source(source)
                chosen, reason = mutation_select.select_from_git(ROOT, args.base, cases, "go")
                print("selection: " + reason, file=sys.stderr)
            result = plan(source, chosen)
        else:
            result = audit(json.loads(args.manifest.read_text(encoding="utf-8")),
                           [p.read_text(encoding="utf-8") for p in args.logs])
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if args.command == "plan" or result["complete"] else 1
    except (OSError, ValueError, KeyError, TypeError) as error:
        # Do not dump untrusted log lines or environment/connection details.
        print("mutation audit: invalid input (" + type(error).__name__ + ")", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
