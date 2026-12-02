"""The single CI result: red unless every planned job succeeded.

    NEEDS='${{ toJSON(needs) }}' python3 .github/ci/verdict.py

A job may be skipped only when the plan of the `changes` job says it is not
needed. A failed or missing plan, a needed job that failed, was cancelled
or was skipped, a job that ran although the plan did not ask for it, and a
job the workflow added without registering it here are all red. Mark only
`ci-result` as the required check in GitHub: then a planned skip never
leaves a pull request waiting.
"""

import json
import os
import sys

from changes import JOB_KEYS

# Job id in ci.yml -> its key in the plan of the changes job.
JOBS = {
    "docs": "docs",
    "lint": "lint",
    "go": "go",
    "panel": "panel",
    "xray-selective": "xray",
    "nginx": "nginx",
    "restore": "restore",
    "shell": "shell",
    "ui": "ui",
}
# Keys that change steps inside a job rather than a whole job.
STEP_KEYS = tuple(k for k in JOB_KEYS if k not in JOBS.values())  # channel, journal


def problems(needs):
    out = []
    unknown = set(needs) - set(JOBS) - {"changes"}
    missing = (set(JOBS) | {"changes"}) - set(needs)
    if unknown:
        out.append("jobs not known to the verdict: %s" % ", ".join(sorted(unknown)))
    if missing:
        out.append("jobs missing from needs: %s" % ", ".join(sorted(missing)))
    changes = needs.get("changes") or {}
    if changes.get("result") != "success":
        out.append("changes: %s (the plan is unknown)" % changes.get("result"))
    plan = changes.get("outputs") or {}
    for key in JOB_KEYS + ("full",):
        if plan.get(key) not in ("true", "false"):
            out.append("plan key %s: %r" % (key, plan.get(key)))
    if plan.get("mutations") not in ("all", "changed"):
        out.append("plan key mutations: %r" % plan.get("mutations"))
    if plan.get("full") == "true" and plan.get("mutations") != "all":
        out.append("a full run must run every mutation")
    for job, key in sorted(JOBS.items()):
        if job not in needs:
            continue
        result = (needs[job] or {}).get("result")
        if plan.get(key) == "true":
            if result != "success":
                out.append("%s was needed and ended %r" % (job, result))
        elif result != "skipped":
            out.append("%s was not planned but ended %r" % (job, result))
    return out


def main():
    needs = json.loads(os.environ["NEEDS"])
    plan = (needs.get("changes") or {}).get("outputs") or {}
    print("plan: full=%s mutations=%s reason=%s" % (plan.get("full"), plan.get("mutations"), plan.get("reason")))
    for job in ["changes"] + sorted(JOBS):
        print("  %-15s %s" % (job, (needs.get(job) or {}).get("result")))
    found = problems(needs)
    for p in found:
        print("PROBLEM: " + p)
    if found:
        sys.exit(1)
    print("ci-result: every planned job succeeded")


if __name__ == "__main__":
    main()
