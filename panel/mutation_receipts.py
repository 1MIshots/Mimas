"""Local-only contract for planned groups and trusted CI job receipts.

No workflow integration, GitHub calls, Go or mutation execution. Inputs named
"jobs" and "expected_identity" must come independently from trusted current
PR/run metadata, not from downloaded artifact claims. Hashes bind content;
they do not attest provenance. The plan must also be independently trusted
(expected inventory and grouping from the checked checkout), not an arbitrary
downloaded plan with self-consistent hashes. See MUTATION-RECEIPTS-REPORT.md.
"""

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

import mutation_audit

IDENTITY_KEYS = {"repository", "event", "head_sha", "base_sha", "tested_sha",
                 "tested_tree_sha", "run_id", "run_attempt"}
MANIFEST_KEYS = {"version", "source_sha256", "scope", "cases", "source_count"}
PLAN_KEYS = {"version", "identity", "planner", "manifest", "groups", "plan_sha256"}
RECEIPT_KEYS = {"version", "plan_sha256", "identity", "group", "job_id", "log"}
JOB_KEYS = {"job_id", "group", "identity", "status", "conclusion"}
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")
GROUP = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
SELECTED = re.compile(r"^\d+/\d+ panel mutations caught \(selected (\d+) of (\d+) for the change\)$")


def object_keys(value, keys):
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError("unexpected object shape")


def positive(value):
    return type(value) is int and value > 0


def identity(value):
    object_keys(value, IDENTITY_KEYS)
    if (not isinstance(value["repository"], str)
            or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value["repository"])
            or value["event"] != "pull_request"
            or not all(isinstance(value[k], str) and SHA.fullmatch(value[k])
                       for k in ("head_sha", "base_sha", "tested_sha", "tested_tree_sha"))
            or not positive(value["run_id"]) or not positive(value["run_attempt"])):
        raise ValueError("invalid PR run identity")


def manifest(value):
    object_keys(value, MANIFEST_KEYS)
    if (type(value["version"]) is not int or value["version"] != 1
            or not isinstance(value["source_sha256"], str)
            or not DIGEST.fullmatch(value["source_sha256"])
            or value["scope"] not in ("all", "changed")
            or not positive(value["source_count"])
            or not isinstance(value["cases"], list)
            or not all(isinstance(n, str) and n and len(n) <= 1024
                       and not any(ord(c) < 32 or ord(c) == 127 for c in n)
                       for n in value["cases"])):
        raise ValueError("invalid manifest")
    names = value["cases"]
    if (len(names) != len(set(names)) or len(names) > value["source_count"]
            or (value["scope"] == "all" and len(names) != value["source_count"])):
        raise ValueError("inconsistent inventory")


def canonical(value):
    # Reject NaN and detach returned plans from caller-owned mutable objects.
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def content_digest(body):
    return hashlib.sha256(canonical(body).encode("utf-8")).hexdigest()


def validate_body(body):
    object_keys(body, PLAN_KEYS - {"plan_sha256"})
    if type(body["version"]) is not int or body["version"] != 1:
        raise ValueError("invalid plan version")
    identity(body["identity"])
    manifest(body["manifest"])
    planner = body["planner"]
    if (not isinstance(planner, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                              for k, v in planner.items())
            or planner.get("full") not in ("true", "false")
            or planner.get("panel") != "true"
            or planner.get("mutations") not in ("all", "changed")):
        raise ValueError("invalid planner outputs")
    if planner["full"] == "true" and planner["mutations"] != "all":
        raise ValueError("inconsistent full-run planner outputs")
    # PANEL_SHARED may demand all while global full is false. A changed
    # selector can fall back to all, but an all plan can never narrow it.
    if planner["mutations"] == "all" and body["manifest"]["scope"] != "all":
        raise ValueError("all mutations require the full manifest")
    groups = body["groups"]
    if (not isinstance(groups, dict) or not 1 <= len(groups) <= 128
            or not all(isinstance(k, str) and GROUP.fullmatch(k) for k in groups)):
        raise ValueError("invalid group names")
    expected = body["manifest"]["cases"]
    seen = []
    for names in groups.values():
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise ValueError("invalid group membership")
        if not names and (expected or len(groups) != 1):
            raise ValueError("empty group")
        chosen = set(names)
        if len(chosen) != len(names) or names != [n for n in expected if n in chosen]:
            raise ValueError("group is not an ordered inventory subset")
        seen.extend(names)
    if len(seen) != len(expected) or set(seen) != set(expected):
        raise ValueError("groups must cover the inventory exactly once")


def build_plan(manifest, planner, identity, groups):
    """Bind existing expected inventory, unchanged planner outputs and groups.

    This is not a splitter or scheduler. It does not choose a larger worker
    count, run cases, alter job skips, or establish that a checkout matches its
    claimed SHAs. The future trusted caller must independently verify them.
    """
    body = {"version": 1, "identity": identity, "planner": planner,
            "manifest": manifest, "groups": groups}
    validate_body(body)
    detached = json.loads(canonical(body))
    return dict(detached, plan_sha256=content_digest(detached))


def validate_plan(plan):
    object_keys(plan, PLAN_KEYS)
    body = {k: v for k, v in plan.items() if k != "plan_sha256"}
    validate_body(body)
    if (not isinstance(plan["plan_sha256"], str) or not DIGEST.fullmatch(plan["plan_sha256"])
            or plan["plan_sha256"] != content_digest(body)):
        raise ValueError("plan content changed")


def audit(plan, receipts, jobs, expected_identity):
    """Require exact group outcomes and independently supplied current job state.

    A successful old group cannot fill a partial rerun: every identity must
    match the same expected attempt. If partial retry outputs mix attempts,
    request a fresh full attempt; never silently relabel old outputs.
    """
    validate_plan(plan)
    identity(expected_identity)
    if not isinstance(receipts, list) or not isinstance(jobs, list):
        raise ValueError("expected receipt and job lists")
    problems = []
    if plan["identity"] != expected_identity:
        problems.append("plan identity is not the expected current PR attempt")
    group_names = set(plan["groups"])
    receipt_groups, job_groups, receipt_ids, job_ids = set(), set(), set(), set()
    trusted_jobs = {}
    for job in jobs:
        object_keys(job, JOB_KEYS)
        identity(job["identity"])
        if (not positive(job["job_id"]) or not isinstance(job["group"], str)
                or not isinstance(job["status"], str) or not isinstance(job["conclusion"], (str, type(None)))):
            raise ValueError("invalid job metadata")
        if job["group"] in job_groups or job["job_id"] in job_ids:
            problems.append("repeated job metadata")
        job_groups.add(job["group"])
        job_ids.add(job["job_id"])
        trusted_jobs[job["group"]] = job
        if job["identity"] != expected_identity:
            problems.append("job identity differs from current PR attempt")
        if job["status"] != "completed" or job["conclusion"] != "success":
            problems.append("group job has not completed successfully")
    for receipt in receipts:
        object_keys(receipt, RECEIPT_KEYS)
        identity(receipt["identity"])
        if (type(receipt["version"]) is not int or receipt["version"] != 1
                or not isinstance(receipt["plan_sha256"], str)
                or not DIGEST.fullmatch(receipt["plan_sha256"])
                or not isinstance(receipt["group"], str) or not positive(receipt["job_id"])
                or not isinstance(receipt["log"], str)):
            raise ValueError("invalid receipt")
        group = receipt["group"]
        if group in receipt_groups or receipt["job_id"] in receipt_ids:
            problems.append("repeated group receipt or job identity")
        receipt_groups.add(group)
        receipt_ids.add(receipt["job_id"])
        if receipt["identity"] != expected_identity or receipt["plan_sha256"] != plan["plan_sha256"]:
            problems.append("receipt identity or plan binding differs")
        job = trusted_jobs.get(group)
        if job is None or job["job_id"] != receipt["job_id"]:
            problems.append("receipt has no matching trusted group job")
        if group not in group_names:
            problems.append("unplanned receipt group")
            continue
        # Group membership, not only global union, is mandatory. A swapped
        # group therefore fails even when every global case appears once.
        expected = dict(plan["manifest"], scope="changed", cases=plan["groups"][group])
        result = mutation_audit.audit(expected, [receipt["log"]])
        if not result["complete"]:
            problems.append("group log does not prove its exact assigned cases")
        for raw in receipt["log"].splitlines():
            line = mutation_audit.PREFIX.sub("", raw).rstrip("\r")
            summary = SELECTED.fullmatch(line)
            if summary and (int(summary[1]) != len(expected["cases"])
                            or int(summary[2]) != expected["source_count"]):
                problems.append("group selection summary differs from manifest")
    if receipt_groups != group_names or job_groups != group_names:
        problems.append("missing or unplanned group receipt or job")
    return {"complete": not problems, "groups": len(group_names),
            "expected": len(plan["manifest"]["cases"]),
            "problems": sorted(set(problems))}


def read_json(path):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result
    def reject_constant(_):
        raise ValueError("invalid JSON constant")
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=pairs, parse_constant=reject_constant)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    make = commands.add_parser("plan")
    for name in ("manifest", "planner", "identity", "groups"):
        make.add_argument(name, type=Path)
    check = commands.add_parser("audit")
    for name in ("plan", "receipts", "jobs", "identity"):
        check.add_argument(name, type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "plan":
            result = build_plan(*(read_json(getattr(args, n)) for n in ("manifest", "planner", "identity", "groups")))
        else:
            result = audit(*(read_json(getattr(args, n)) for n in ("plan", "receipts", "jobs", "identity")))
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return 0 if args.command == "plan" or result["complete"] else 1
    except (OSError, ValueError, TypeError, KeyError) as error:
        # Do not echo artifact content, paths or untrusted service messages.
        print("mutation receipts: invalid input (" + type(error).__name__ + ")", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
