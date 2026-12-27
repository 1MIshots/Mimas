"""Local orchestration with verified Git objects and an injected trusted transport.

No network/credential provider, workflow integration, Go or case execution.
Context, planner, selector and transport are trusted caller capabilities, never
artifact data. JSON transcripts are only fixtures, not authenticated API data.
The artifact API cannot attest uploader identity; a future trusted workflow must
constrain uploaders and authenticate current event/run/head/base independently.
"""

import argparse
import copy
from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
import sys

import mutation_metadata as metadata
import mutation_partition as partition
import mutation_receipts as receipts

SOURCE = "panel/mutation_check.py"


@dataclass(frozen=True)
class Checkout:
    root: Path
    head_sha: str
    base_sha: str
    tested_sha: str
    tested_tree_sha: str
    source: str


def _git(root, *args):
    # No shell, external diff, fsmonitor hook, network or replacement objects.
    # Object IDs are full validated SHAs, never refs supplied by an artifact.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_NO_REPLACE_OBJECTS="1", GIT_GRAFT_FILE=os.devnull, GIT_TERMINAL_PROMPT="0")
    result = subprocess.run(["git", "-c", "core.fsmonitor=false", "-c",
                             "core.hooksPath=" + os.devnull, "-c", "protocol.allow=never",
                             *args], cwd=root, env=env, capture_output=True,
                            timeout=20, check=False)
    if result.returncode:
        raise ValueError("checkout verification failed")
    return result.stdout.decode("utf-8")


def verify_checkout(root, identity, mode):
    """Read the fixed regular source blob only from the verified tested commit.

    Head mode tests the PR head with an ancestral base. Merge mode requires the
    exact two ordered parents base/head, not just a plausible tree hash. This
    verifies local graph/object consistency, not remote PR authenticity. A clean
    nonignored worktree is required; ignored outputs are never source inputs.
    """
    receipts.identity(identity)
    if mode not in ("head", "merge"):
        raise ValueError("invalid checkout mode")
    root = Path(root).resolve(strict=True)
    if _git(root, "rev-parse", "--show-toplevel").strip() != str(root):
        raise ValueError("checkout root is not the Git root")
    if any(line[:2] != "H " for line in _git(root, "ls-files", "-v").splitlines()):
        raise ValueError("unsupported hidden or unmerged index entries")
    if _git(root, "status", "--porcelain=v1", "--untracked-files=all"):
        raise ValueError("checkout is not clean")
    tested, head, base = (identity[k] for k in ("tested_sha", "head_sha", "base_sha"))
    for sha in (tested, head, base):
        if _git(root, "cat-file", "-t", sha).strip() != "commit":
            raise ValueError("checkout identity does not name commits")
    if (_git(root, "rev-parse", "HEAD").strip() != tested
            or _git(root, "rev-parse", tested + "^{tree}").strip() != identity["tested_tree_sha"]):
        raise ValueError("tested checkout differs from trusted identity")
    if mode == "head":
        if tested != head:
            raise ValueError("head checkout is not the expected PR head")
        _git(root, "merge-base", "--is-ancestor", base, head)
    else:
        headers = _git(root, "cat-file", "-p", tested).partition("\n\n")[0].splitlines()
        parents = [line[len("parent "):] for line in headers if line.startswith("parent ")]
        if parents != [base, head]:
            raise ValueError("merge checkout does not bind exact base and head")
    entry = _git(root, "ls-tree", tested, "--", SOURCE).strip()
    if not entry.startswith("100644 blob ") or not entry.endswith("\t" + SOURCE):
        raise ValueError("runner source must be a regular committed blob")
    source = _git(root, "show", tested + ":" + SOURCE)
    return Checkout(root, head, base, tested, identity["tested_tree_sha"], source)


def _context(context, planner):
    if not isinstance(context, dict) or not isinstance(context.get("event"), str) or not context["event"]:
        raise ValueError("invalid trusted context")
    partition._planner(planner)
    active = context["event"] == "pull_request" and planner["panel"] == "true"
    if active:
        receipts.object_keys(context, {"event", "identity", "api_head_sha", "checkout_mode"})
        receipts.identity(context["identity"])
        if (context["identity"]["event"] != context["event"]
                or not isinstance(context["api_head_sha"], str)
                or not receipts.SHA.fullmatch(context["api_head_sha"])):
            raise ValueError("inconsistent trusted context")
    else:
        receipts.object_keys(context, {"event"})
    return active


def prepare(root, context, planner, selector=None, max_groups=1):
    """Derive a fresh plan, never accept a downloaded plan or name manifest.

    Changed-mode selector(checkout) is independently trusted code deriving
    names (or conservative None/all) from this exact snapshot; no selector file
    from an artifact is used. It must not change the checkout. All mode never
    invokes it. API SHA is independently trusted and distinct from tested SHA.
    """
    context, planner = copy.deepcopy(context), copy.deepcopy(planner)
    active = _context(context, planner)
    if not active:
        if selector is not None:
            raise ValueError("non-grouped path cannot consume a selector")
        return partition.dispatch(context["event"], None, None, planner, max_groups=max_groups)
    snapshot = verify_checkout(root, context["identity"], context["checkout_mode"])
    if planner["mutations"] == "changed":
        if not callable(selector):
            raise ValueError("changed plan requires a trusted selector")
        chosen = selector(snapshot)
        if chosen is not None and (not isinstance(chosen, (list, tuple, set))
                or not all(isinstance(n, str) for n in chosen)
                or len(chosen) != len(set(chosen))):
            raise ValueError("invalid selector result")
    else:
        chosen = None
    expected = partition.expected_manifest(snapshot.source, chosen)
    result = partition.dispatch(context["event"], expected, expected, planner,
                                context["identity"], max_groups)
    if verify_checkout(root, context["identity"], context["checkout_mode"]) != snapshot:
        raise ValueError("checkout changed during planning")
    return result


def collect_pages(transport, identity, kind):
    """Fetch every bounded unfiltered page at collector-generated endpoints."""
    pages, total = [], None
    for number in range(1, metadata.MAX_RECORDS // metadata.PER_PAGE + 1):
        path = metadata.endpoint(identity, kind, number)
        body = copy.deepcopy(transport.request_json(path))
        if not isinstance(body, dict) or not {"total_count", kind} <= set(body):
            raise ValueError("invalid listing response")
        count = body["total_count"]
        if type(count) is not int or not 0 <= count <= metadata.MAX_RECORDS:
            raise ValueError("invalid listing total")
        if total is None:
            total = count
        elif count != total:
            raise ValueError("listing changed during collection")
        pages.append({"path": path, "body": body})
        if number == max(1, (total + metadata.PER_PAGE - 1) // metadata.PER_PAGE):
            metadata.flatten_pages(pages, identity, kind)
            return pages
    raise ValueError("listing exceeds collection bound")


def _download_ids(plan, context, job_pages, artifact_pages):
    """Refuse invalid groups/outcomes before downloading any receipt content."""
    identity = context["identity"]
    api_head = context["api_head_sha"]
    root = f"https://api.github.com/repos/{identity['repository']}/actions"
    jobs = metadata.flatten_pages(job_pages, identity, "jobs")
    groups, seen = set(plan["groups"]), set()
    for job in jobs:
        if (type(job.get("run_id")) is not int or job.get("run_id") != identity["run_id"]
                or job.get("head_sha") != api_head
                or job.get("run_url") != f"{root}/runs/{identity['run_id']}"
                or job.get("url") != f"{root}/jobs/{job['id']}"
                or not isinstance(job.get("name"), str)):
            raise ValueError("job differs from trusted run")
        if "run_attempt" in job and (type(job["run_attempt"]) is not int
                                     or job["run_attempt"] != identity["run_attempt"]):
            raise ValueError("job belongs to another attempt")
        if job["name"].startswith(metadata.JOB_PREFIX):
            group = job["name"][len(metadata.JOB_PREFIX):]
            if (group not in groups or group in seen
                    or job.get("status") != "completed" or job.get("conclusion") != "success"):
                raise ValueError("group job missing, repeated or not successful")
            seen.add(group)
    if seen != groups:
        raise ValueError("not every current group completed")
    expected = {metadata.artifact_name(identity, group): group for group in groups}
    prefix = f"{metadata.ARTIFACT_PREFIX}{identity['run_id']}-{identity['run_attempt']}-"
    selected, seen = [], set()
    for artifact in metadata.flatten_pages(artifact_pages, identity, "artifacts"):
        name = artifact.get("name")
        if not isinstance(name, str):
            raise ValueError("invalid artifact name")
        if not name.startswith(prefix):
            continue
        run = artifact.get("workflow_run")
        if (name not in expected or name in seen or artifact.get("expired") is not False
                or not isinstance(run, dict) or type(run.get("id")) is not int
                or run.get("id") != identity["run_id"] or run.get("head_sha") != api_head):
            raise ValueError("invalid current artifact")
        seen.add(name)
        selected.append(artifact["id"])
    if seen != set(expected):
        raise ValueError("missing current artifact")
    return selected


def collect(root, context, planner, transport, selector=None, max_groups=1):
    """Plan locally, collect trusted snapshots, audit; never emit a CI verdict.

    transport.request_json(path) supplies raw API listing bodies and
    transport.download_receipt(id) supplies decoded receipt dictionaries bound
    to the requested artifact ID. Only a trusted provider may implement these
    capabilities. There is deliberately no built-in network or ZIP downloader.
    """
    context, planner = copy.deepcopy(context), copy.deepcopy(planner)
    result = prepare(root, context, planner, selector, max_groups)
    if result["path"] != "grouped-pr":
        return dict(result, audit=None)  # legacy/skip is not aggregate success
    identity = context["identity"]
    jobs = collect_pages(transport, identity, "jobs")
    artifacts = collect_pages(transport, identity, "artifacts")
    downloads = [{"artifact_id": ident, "receipt": copy.deepcopy(transport.download_receipt(ident))}
                 for ident in _download_ids(result["plan"], context, jobs, artifacts)]
    audited = metadata.audit(result["plan"], identity, context["api_head_sha"], jobs, artifacts, downloads)
    verify_checkout(root, identity, context["checkout_mode"])
    return dict(result, audit=audited)


class Transcript:
    """Explicit inert CLI fixture provider; files do NOT authenticate GitHub."""
    def __init__(self, value):
        receipts.object_keys(value, {"responses", "receipts"})
        if not isinstance(value["responses"], dict) or not isinstance(value["receipts"], dict):
            raise ValueError("invalid transcript")
        self.value = copy.deepcopy(value)

    def request_json(self, path):
        return self.value["responses"][path]

    def download_receipt(self, ident):
        return self.value["receipts"][str(ident)]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("plan", "audit"))
    parser.add_argument("--checkout", required=True, type=Path)
    parser.add_argument("--context", required=True, type=Path)
    parser.add_argument("--planner", required=True, type=Path)
    parser.add_argument("--selection", type=Path, help="independent trusted selector output; fixture only")
    parser.add_argument("--transcript", type=Path, help="inert fixture, not authenticated API data")
    parser.add_argument("--max-groups", type=int, default=1)
    args = parser.parse_args(argv)
    try:
        context, planner = receipts.read_json(args.context), receipts.read_json(args.planner)
        selected = receipts.read_json(args.selection) if args.selection else None
        selector = (lambda _: selected) if args.selection else None
        if args.command == "plan":
            if args.transcript:
                raise ValueError("plan cannot consume transport data")
            result = prepare(args.checkout, context, planner, selector, args.max_groups)
        else:
            transport = Transcript(receipts.read_json(args.transcript)) if args.transcript else None
            result = collect(args.checkout, context, planner, transport, selector, args.max_groups)
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return 1 if result.get("audit") and not result["audit"]["complete"] else 0
    except (OSError, ValueError, TypeError, KeyError, AttributeError, SyntaxError,
            subprocess.TimeoutExpired) as error:
        print("mutation collect: invalid input (" + type(error).__name__ + ")", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
