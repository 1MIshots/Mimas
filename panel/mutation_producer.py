"""Local-only producer for inert, explicitly successful group observations.

This never runs cases, invokes a test runner, uploads an artifact, or enables a
workflow. Context, planner, selector, group and job ID are independently trusted
caller inputs. An outcome is only an observation to validate, not proof of an
actual job success; the collector separately fetches current jobs and artifacts.
"""

import argparse
import base64
import hashlib
import io
import json
from pathlib import Path
import stat
import sys
import zipfile

import mutation_collect as collector
import mutation_metadata as metadata
import mutation_receipts as receipts
import mutation_transport as transport

MAX_INPUT_BYTES = 1_048_576
MAX_RESULTS = 10_000
OUTCOME_KEYS = {"identity", "plan_sha256", "group", "job_id", "status",
                "conclusion", "exit_code", "results"}


def _bounded(value):
    """Bound the serialization of a caller-owned value, not Python/RSS usage."""
    raw = receipts.canonical(value).encode("utf-8")
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError("input exceeds limit")
    return raw


def _archive(receipt):
    raw = _bounded(receipt)
    output = io.BytesIO()
    entry = zipfile.ZipInfo(transport.RECEIPT_NAME, (1980, 1, 1, 0, 0, 0))
    entry.create_system = 3
    entry.external_attr = (stat.S_IFREG | 0o600) << 16
    entry.compress_type = zipfile.ZIP_STORED
    with zipfile.ZipFile(output, "w", allowZip64=False) as archive:
        archive.writestr(entry, raw)
    value = output.getvalue()
    if len(value) > transport.MAX_ZIP_BYTES:
        raise ValueError("archive exceeds limit")
    return value


def produce(root, context, planner, group=None, job_id=None, outcome=None,
            selector=None, max_groups=1):
    """Derive a fresh verified plan and create exactly one assigned receipt.

    ``results`` must be the exact ordered assigned cases, each explicitly
    successful. No partial artifact is returned on an invalid observation.
    Raw ZIP SHA-256 binds bytes only, not uploader identity or job success.
    The unchanged non-PR full path and planned PR skip emit no artifact and
    must still use the existing aggregate verdict; they are not success here.
    """
    try:
        context = json.loads(_bounded(context))
        planner = json.loads(_bounded(planner))
        if outcome is not None:
            outcome = json.loads(_bounded(outcome))
        dispatch = collector.prepare(root, context, planner, selector, max_groups)
        if dispatch["path"] != "grouped-pr":
            if group is not None or job_id is not None or outcome is not None:
                raise ValueError("non-grouped path cannot consume outcomes")
            return dict(dispatch, artifact=None)
        plan = dispatch["plan"]
        _bounded(plan)
        if (type(group) is not str or group not in plan["groups"]
                or not receipts.positive(job_id)):
            raise ValueError("invalid trusted group invocation")
        receipts.object_keys(outcome, OUTCOME_KEYS)
        receipts.identity(outcome["identity"])
        if (outcome["identity"] != plan["identity"]
                or outcome["plan_sha256"] != plan["plan_sha256"]
                or outcome["group"] != group or type(outcome["group"]) is not str
                or type(outcome["job_id"]) is not int or outcome["job_id"] != job_id
                or outcome["status"] != "completed" or outcome["conclusion"] != "success"
                or type(outcome["exit_code"]) is not int or outcome["exit_code"] != 0):
            raise ValueError("unsuccessful or foreign group observation")
        expected = plan["groups"][group]
        observed = outcome["results"]
        if (type(observed) is not list or len(observed) > MAX_RESULTS
                or len(observed) != len(expected)):
            raise ValueError("incomplete group observation")
        for row, name in zip(observed, expected):
            receipts.object_keys(row, {"case", "status"})
            if type(row["case"]) is not str or row["case"] != name or row["status"] != "success":
                raise ValueError("case observation differs from assignment")
        log = "\n".join([*("CAUGHT " + name for name in expected),
                         f"{len(expected)}/{len(expected)} panel mutations caught "
                         f"(selected {len(expected)} of {plan['manifest']['source_count']} for the change)"])
        receipt = dict(version=1, identity=plan["identity"], plan_sha256=plan["plan_sha256"],
                       group=group, job_id=job_id, log=log)
        expected_manifest = dict(plan["manifest"], scope="changed", cases=expected)
        if not receipts.mutation_audit.audit(expected_manifest, [log])["complete"]:
            raise ValueError("assigned names cannot form an exact group log")
        raw = _archive(receipt)
        # Do not publish even an inert artifact if a trusted selector/provider
        # side effect changed the checkout after the independent planning pass.
        collector.verify_checkout(root, context["identity"], context["checkout_mode"])
        return dict(dispatch, artifact={"name": metadata.artifact_name(plan["identity"], group),
                    "receipt": receipt, "zip": raw,
                    "digest": "sha256:" + hashlib.sha256(raw).hexdigest()})
    except Exception:
        # No raw case names, archive bytes, service text or local paths.
        raise ValueError("group observation could not produce a receipt") from None


def _read_bytes(path):
    # CLI files are local caller-controlled inputs; no pipes/devices/archives.
    path = Path(path)
    before = path.stat()
    if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_INPUT_BYTES:
        raise ValueError("invalid input file")
    with path.open("rb") as stream:
        raw = stream.read(MAX_INPUT_BYTES + 1)
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError("input exceeds limit")
    return raw


def _read_json(path):
    return transport._json(_read_bytes(path))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkout", required=True, type=Path)
    parser.add_argument("--context", required=True, type=Path)
    parser.add_argument("--planner", required=True, type=Path)
    parser.add_argument("--group")
    parser.add_argument("--job-id", type=int)
    parser.add_argument("--outcome", type=Path)
    parser.add_argument("--selection", type=Path)
    parser.add_argument("--max-groups", type=int, default=1)
    args = parser.parse_args(argv)
    try:
        # Selection is a separately trusted CLI fixture, never artifact data.
        selected = json.loads(_read_bytes(args.selection)) if args.selection else None
        if args.selection and (selected is not None and (type(selected) is not list
                or not all(type(name) is str for name in selected)
                or len(selected) != len(set(selected)))):
            raise ValueError("invalid trusted selector result")
        result = produce(args.checkout, _read_json(args.context), _read_json(args.planner),
                         args.group, args.job_id, _read_json(args.outcome) if args.outcome else None,
                         (lambda _: selected) if args.selection else None, args.max_groups)
        if result["artifact"] is not None:
            artifact = dict(result["artifact"])
            artifact["zip_base64"] = base64.b64encode(artifact.pop("zip")).decode("ascii")
            result = dict(result, artifact=artifact)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, sort_keys=True))
        return 0
    except Exception:
        print("group producer: invalid input", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
