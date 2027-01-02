"""Local adapter from independently trusted Actions snapshots to receipt audit.

This module does not fetch, authenticate or download anything. The caller must
obtain complete unfiltered API pages from the exact endpoints, bind the current
API head SHA independently, and derive the plan/identity from a verified checkout
and planner. JSON input or content hashes alone establish none of that trust.
API metadata does not attest the tested checkout or identify an artifact's
uploader job. A future trusted workflow must constrain uploaders accordingly.
No workflow integration, Go, network, or mutation execution is performed here.
"""

import argparse
import copy
import json
from pathlib import Path
import sys

import mutation_receipts as receipts

PER_PAGE = 100
MAX_RECORDS = 10000
JOB_PREFIX = "mimas-panel-group-"
ARTIFACT_PREFIX = "mimas-panel-receipt-"


def job_name(group):
    if not isinstance(group, str) or not receipts.GROUP.fullmatch(group):
        raise ValueError("invalid group")
    return JOB_PREFIX + group


def artifact_name(identity, group):
    receipts.identity(identity)
    job_name(group)
    return f"{ARTIFACT_PREFIX}{identity['run_id']}-{identity['run_attempt']}-{group}"


def endpoint(identity, kind, page):
    receipts.identity(identity)
    if kind not in ("jobs", "artifacts") or not receipts.positive(page):
        raise ValueError("invalid endpoint")
    root = f"/repos/{identity['repository']}/actions/runs/{identity['run_id']}"
    if kind == "jobs":
        root += f"/attempts/{identity['run_attempt']}"
    return f"{root}/{kind}?per_page={PER_PAGE}&page={page}"


def flatten_pages(pages, identity, kind):
    """Require every page, stable totals, full intermediate pages, unique IDs.

    Envelopes record requests made by the trusted collector, not claims read
    from artifacts. No filtering by name or 'latest' run jobs is supported.
    Caller must retry from page one if the live listing changes while read.
    """
    if not isinstance(pages, list) or not 1 <= len(pages) <= MAX_RECORDS // PER_PAGE:
        raise ValueError("invalid pages")
    total, rows, ids = None, [], set()
    for number, page in enumerate(pages, 1):
        receipts.object_keys(page, {"path", "body"})
        if page["path"] != endpoint(identity, kind, number):
            raise ValueError("wrong listing endpoint or page order")
        body = page["body"]
        if not isinstance(body, dict) or not {"total_count", kind} <= set(body):
            raise ValueError("invalid listing body")
        count = body["total_count"]
        if type(count) is not int or not 0 <= count <= MAX_RECORDS:
            raise ValueError("invalid listing total")
        if total is None:
            total = count
        elif count != total:
            raise ValueError("listing changed between pages")
        expected_pages = max(1, (total + PER_PAGE - 1) // PER_PAGE)
        if len(pages) != expected_pages:
            raise ValueError("incomplete or excess pages")
        items = body[kind]
        expected_count = min(PER_PAGE, max(0, total - (number - 1) * PER_PAGE))
        if not isinstance(items, list) or len(items) != expected_count:
            raise ValueError("truncated listing page")
        for item in items:
            if not isinstance(item, dict) or not receipts.positive(item.get("id")):
                raise ValueError("invalid listing record")
            if item["id"] in ids:
                raise ValueError("repeated listing ID")
            ids.add(item["id"])
            rows.append(item)
    return rows


def audit(plan, expected_identity, api_head_sha, job_pages, artifact_pages, downloads):
    """Audit separate group receipts against trusted current-attempt jobs.

    api_head_sha is the independently observed API run SHA. It is deliberately
    separate from the verified checkout's tested_sha/tested_tree_sha; this
    adapter makes no undocumented assumption about PR merge-vs-head semantics.
    It must not be copied from an artifact or inferred from the first job.
    Old-attempt artifacts may exist in the run-scoped listing but never count.
    Only selected group jobs are required to succeed; unrelated planned skips
    remain for the existing ci-result gate, which this adapter does not replace.
    """
    receipts.validate_plan(plan)
    receipts.identity(expected_identity)
    if plan["identity"] != expected_identity:
        raise ValueError("plan is not the expected attempt")
    if not isinstance(api_head_sha, str) or not receipts.SHA.fullmatch(api_head_sha):
        raise ValueError("invalid trusted API head")
    groups = set(plan["groups"])
    root = f"https://api.github.com/repos/{expected_identity['repository']}/actions"
    jobs = []
    for job in flatten_pages(job_pages, expected_identity, "jobs"):
        if (job.get("run_id") != expected_identity["run_id"]
                or type(job.get("run_id")) is not int
                or job.get("head_sha") != api_head_sha
                or job.get("run_url") != f"{root}/runs/{expected_identity['run_id']}"
                or job.get("url") != f"{root}/jobs/{job['id']}"
                or not isinstance(job.get("name"), str)
                or not isinstance(job.get("status"), str)
                or not isinstance(job.get("conclusion"), (str, type(None)))):
            raise ValueError("job does not match trusted run metadata")
        # GitHub's documented job examples do not require run_attempt. The
        # attempt-specific request path supplies it; never use run-wide latest.
        if "run_attempt" in job and (type(job["run_attempt"]) is not int
                                     or job["run_attempt"] != expected_identity["run_attempt"]):
            raise ValueError("job is from another attempt")
        if job["name"].startswith(JOB_PREFIX):
            group = job["name"][len(JOB_PREFIX):]
            if group not in groups:
                raise ValueError("unplanned group job")
            jobs.append({"job_id": job["id"], "group": group,
                         "identity": copy.deepcopy(expected_identity),
                         "status": job["status"], "conclusion": job["conclusion"]})
    names = {artifact_name(expected_identity, group): group for group in groups}
    current_prefix = f"{ARTIFACT_PREFIX}{expected_identity['run_id']}-{expected_identity['run_attempt']}-"
    selected, selected_groups = {}, set()
    for artifact in flatten_pages(artifact_pages, expected_identity, "artifacts"):
        name = artifact.get("name")
        if not isinstance(name, str):
            raise ValueError("invalid artifact name")
        if not name.startswith(current_prefix):
            continue
        if name not in names:
            raise ValueError("unplanned current attempt artifact")
        run = artifact.get("workflow_run")
        if (artifact.get("expired") is not False or not isinstance(run, dict)
                or type(run.get("id")) is not int
                or run.get("id") != expected_identity["run_id"]
                or run.get("head_sha") != api_head_sha):
            raise ValueError("artifact does not match trusted run metadata")
        group = names[name]
        if group in selected_groups:
            raise ValueError("ambiguous group artifacts")
        selected_groups.add(group)
        selected[artifact["id"]] = group
    if selected_groups != groups:
        raise ValueError("missing current attempt group artifact")
    # No matrix outputs mapping is accepted: one shared last-writer-wins key
    # cannot represent multiple independent group receipts.
    if not isinstance(downloads, list):
        raise ValueError("expected individual artifact downloads")
    seen, bound_receipts = set(), []
    for download in downloads:
        receipts.object_keys(download, {"artifact_id", "receipt"})
        ident = download["artifact_id"]
        if not receipts.positive(ident) or ident not in selected or ident in seen:
            raise ValueError("unselected or duplicate artifact download")
        seen.add(ident)
        receipt = download["receipt"]
        if not isinstance(receipt, dict) or receipt.get("group") != selected[ident]:
            raise ValueError("artifact and receipt group differ")
        bound_receipts.append(receipt)
    if seen != set(selected):
        raise ValueError("missing artifact download")
    return receipts.audit(plan, bound_receipts, jobs, expected_identity)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("plan", "context", "job_pages", "artifact_pages", "downloads"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args(argv)
    try:
        context = receipts.read_json(args.context)
        receipts.object_keys(context, {"identity", "api_head_sha"})
        result = audit(receipts.read_json(args.plan), context["identity"], context["api_head_sha"],
                       *(receipts.read_json(getattr(args, name))
                         for name in ("job_pages", "artifact_pages", "downloads")))
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return 0 if result["complete"] else 1
    except (OSError, ValueError, TypeError, KeyError) as error:
        # Never echo untrusted records, filesystem paths, or service messages.
        print("mutation metadata: invalid input (" + type(error).__name__ + ")", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
