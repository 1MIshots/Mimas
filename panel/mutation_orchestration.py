"""Local inert orchestration rehearsal; never an Actions or execution verdict.

Assignments, context, planner and selector are independently trusted caller
inputs. Observations and needs are synthetic fixtures, NOT authenticated jobs.
Only the existing producer and bounded ZIP collector are exercised: no cases,
DB, API, upload, workflow, shell command or external network is run. The existing
CI verdict is invoked unmodified, on the fixture's unrelated job results and a
locally derived grouped Panel placeholder. Nothing enables a live gate.
"""

import argparse
import copy
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

import mutation_collect as collector
import mutation_metadata as metadata
import mutation_producer as producer
import mutation_receipts as receipts
import mutation_transport as transport

BASELINE = "baseline"
BASELINE_CHECKS = ("postgresql", "TestA2Lifecycle", "TestRecoveryFromTheSameBackupTwice")
PHASES = ("setup", "work", "upload", "cleanup")
LABEL = re.compile(r"[a-z][a-z0-9-]{0,62}\Z")
MAX_INPUT_BYTES = 1_048_576


def _copy(value):
    raw = receipts.canonical(value).encode("utf-8")
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError("fixture too large")
    return json.loads(raw)


def _assignments(rows, groups):
    if type(rows) is not list or len(rows) != len(groups) + 1:
        raise ValueError("exact baseline and group assignments required")
    ids, workspaces, databases, found = set(), set(), set(), {}
    for row in rows:
        receipts.object_keys(row, {"name", "job_id", "workspace", "database"})
        name = row["name"]
        if (type(name) is not str or name not in {BASELINE, *groups} or name in found
                or not receipts.positive(row["job_id"]) or row["job_id"] in ids):
            raise ValueError("invalid or duplicate assignment")
        for field, used in (("workspace", workspaces), ("database", databases)):
            value = row[field]
            if type(value) is not str or not LABEL.fullmatch(value) or value in used:
                raise ValueError("resources must be distinct synthetic labels")
            used.add(value)
        ids.add(row["job_id"])
        found[name] = row
    if set(found) != {BASELINE, *groups}:
        raise ValueError("missing baseline or group assignment")
    return found


def _observations(rows, assignments, plan, api_head_sha):
    if type(rows) is not list or len(rows) != len(assignments):
        raise ValueError("exact observations required")
    found = {}
    for row in rows:
        receipts.object_keys(row, {"name", "api_head_sha", "outcome", "phases_ms"})
        name, outcome = row["name"], row["outcome"]
        if (type(name) is not str or name not in assignments or name in found
                or row["api_head_sha"] != api_head_sha):
            raise ValueError("unexpected observation")
        receipts.object_keys(outcome, producer.OUTCOME_KEYS)
        receipts.identity(outcome["identity"])
        if (outcome["identity"] != plan["identity"]
                or outcome["plan_sha256"] != plan["plan_sha256"]
                or type(outcome["group"]) is not str or outcome["group"] != name
                or type(outcome["job_id"]) is not int
                or outcome["job_id"] != assignments[name]["job_id"]
                or outcome["status"] != "completed" or outcome["conclusion"] != "success"
                or type(outcome["exit_code"]) is not int or outcome["exit_code"] != 0):
            raise ValueError("foreign or unsuccessful job observation")
        phases = row["phases_ms"]
        receipts.object_keys(phases, set(PHASES))
        if any(type(phases[key]) is not int or not 0 <= phases[key] <= 86_400_000 for key in PHASES):
            raise ValueError("invalid synthetic duration")
        if name == BASELINE:
            expected = [{"case": name, "status": "success"} for name in BASELINE_CHECKS]
            if outcome["results"] != expected:
                raise ValueError("all ordinary baseline checks required exactly once")
        found[name] = row
    return found


class _Provider:
    """Generated in-memory API-shaped data, explicitly NOT independent API proof."""
    def __init__(self, values):
        self.values = values

    def open_read(self, path):
        return io.BytesIO(self.values[path])


def _collect(root, context, planner, assignments, observations, selector, max_groups):
    identity = context["identity"]
    api = "https://api.github.com/repos/" + identity["repository"] + "/actions"
    run_path = f"/repos/{identity['repository']}/actions/runs/{identity['run_id']}"
    values = {run_path: json.dumps(dict(id=identity["run_id"], run_attempt=identity["run_attempt"],
                  head_sha=context["api_head_sha"], event=context["event"],
                  repository={"full_name": identity["repository"]}, url="https://api.github.com"+run_path)).encode()}
    jobs, artifacts = [], []
    for index, (name, assignment) in enumerate(assignments.items(), 1):
        if name == BASELINE:
            continue
        job_id = assignment["job_id"]
        result = producer.produce(root, context, planner, name, job_id,
                                  observations[name]["outcome"], selector, max_groups)
        artifact = result["artifact"]
        jobs.append(dict(id=job_id, name=metadata.job_name(name), status="completed", conclusion="success",
                         run_id=identity["run_id"], run_attempt=identity["run_attempt"],
                         head_sha=context["api_head_sha"], run_url=api+f"/runs/{identity['run_id']}",
                         url=api+f"/jobs/{job_id}"))
        artifacts.append(dict(id=index, name=artifact["name"], digest=artifact["digest"], expired=False,
                              workflow_run={"id": identity["run_id"], "head_sha": context["api_head_sha"]}))
        values[f"/repos/{identity['repository']}/actions/artifacts/{index}/zip"] = artifact["zip"]
    # Exercise pagination using precisely the collector's generated endpoints.
    for kind, rows in (("jobs", jobs), ("artifacts", artifacts)):
        for offset in range(0, max(1, len(rows)), metadata.PER_PAGE):
            page = offset // metadata.PER_PAGE + 1
            values[metadata.endpoint(identity, kind, page)] = json.dumps(
                {"total_count": len(rows), kind: rows[offset:offset+metadata.PER_PAGE]}).encode()
    return transport.collect(root, context, planner, _Provider(values), selector, max_groups)


def _verdict(needs):
    env = dict(os.environ, NEEDS=receipts.canonical(needs))
    # Fixed local repository script, not a path from the observation/checkout.
    script = Path(__file__).resolve().parents[1] / ".github/ci/verdict.py"
    result = subprocess.run([sys.executable, str(script)], env=env, capture_output=True, timeout=20)
    if result.returncode not in (0, 1):
        raise ValueError("legacy verdict could not evaluate fixture")
    return result.returncode == 0


def rehearse(root, context, planner, assignments, fixture, selector=None, max_groups=1):
    """Exercise exact groups plus one baseline, then the unchanged CI verdict.

    ``assignments`` is separate trusted invocation data, not inferred from job
    outcomes. Resource labels model isolated per-job directories/databases;
    they do not allocate them. ``phases_ms`` are declared fixture durations,
    never measured Actions performance. Baseline precedes parallel groups.
    No result authenticates a job or uploader, or accepts actual CI/release.
    """
    started = time.monotonic()
    try:
        context, planner, assignments, fixture = map(_copy, (context, planner, assignments, fixture))
        receipts.object_keys(fixture, {"needs", "observations"})
        needs = fixture["needs"]
        if (not isinstance(needs, dict) or not isinstance(needs.get("changes"), dict)
                or needs["changes"].get("outputs") != planner):
            raise ValueError("fixture cannot replace the independently trusted planner")
        dispatch = collector.prepare(root, context, planner, selector, max_groups)
        audit, schedule, timing = None, [], None
        if dispatch["path"] == "grouped-pr":
            if needs.get("panel") != {"result": "local-groups"}:
                raise ValueError("grouped Panel must be an explicit inert placeholder")
            plan = dispatch["plan"]
            assigned = _assignments(assignments, plan["groups"])
            observed = _observations(fixture["observations"], assigned, plan, context["api_head_sha"])
            # Missing/failed baseline has already stopped us before producing receipts.
            collected = _collect(root, context, planner, assigned, observed, selector, max_groups)
            if collected["plan"] != plan or not collected["audit"]["complete"]:
                raise ValueError("group collection did not close the exact plan")
            audit = collected["audit"]
            needs["panel"] = {"result": "success"}
            schedule = [dict(assigned[name], after=[] if name == BASELINE else [BASELINE])
                        for name in (BASELINE, *plan["groups"])]
            sums = {name: sum(row["phases_ms"].values()) for name, row in observed.items()}
            timing = dict(source="declared synthetic fixture milliseconds, not Actions measurements",
                          phases_ms={name: row["phases_ms"] for name, row in observed.items()},
                          critical_path_ms=sums[BASELINE]+max(sums[g] for g in plan["groups"]),
                          summed_runner_ms=sum(sums.values()))
            collector.verify_checkout(root, context["identity"], context["checkout_mode"])
        elif assignments != [] or fixture["observations"] != []:
            raise ValueError("legacy/skip cannot consume a grouped fixture")
        complete = _verdict(needs)
        return dict(version=1, path=dispatch["path"], planner=dispatch["planner"], schedule=schedule,
                    audit=audit, declared_timing=timing, rehearsal_complete=complete,
                    fixture_elapsed_seconds=time.monotonic()-started,
                    evidence="inert local rehearsal only, not authenticated jobs or CI success")
    except Exception:
        raise ValueError("orchestration rehearsal refused fixture") from None


def _read(path, object_only=True):
    raw = producer._read_bytes(path)
    # Reuse duplicate-key/nonfinite rejection for top-level lists as well.
    return transport._json(raw) if object_only else transport._json(b'{"value":' + raw + b'}')["value"]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", required=True, type=Path)
    parser.add_argument("--context", required=True, type=Path)
    parser.add_argument("--planner", required=True, type=Path)
    parser.add_argument("--assignments", required=True, type=Path)
    parser.add_argument("--fixture", required=True, type=Path)
    parser.add_argument("--selection", type=Path)
    parser.add_argument("--max-groups", type=int, default=1)
    args = parser.parse_args(argv)
    try:
        selected = _read(args.selection, False) if args.selection else None
        if args.selection and selected is not None and (type(selected) is not list
                or any(type(name) is not str for name in selected) or len(selected) != len(set(selected))):
            raise ValueError("invalid trusted selection")
        result = rehearse(args.checkout, _read(args.context), _read(args.planner),
                          _read(args.assignments, False), _read(args.fixture),
                          (lambda _: selected) if args.selection else None, args.max_groups)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, sort_keys=True))
        return 0 if result["rehearsal_complete"] else 1
    except Exception:
        print("orchestration rehearsal: invalid fixture", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
