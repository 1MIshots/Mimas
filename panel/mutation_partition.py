"""Pure local partition planning; this module never schedules or executes cases.

The caller must supply a manifest independently derived from the verified
checkout and selector, not trust a candidate artifact's self-consistent hash.
``build_plan`` compares the candidate with that expected manifest before using
it. ``dispatch`` preserves the existing strict all-cases path for non-PR
triggers; it does not fabricate PR identities for them. No workflow uses this
module yet. See MUTATION-PARTITION-REPORT.md for the trust boundary.
"""

import argparse
import json
from pathlib import Path
import sys

import mutation_audit
import mutation_receipts as receipts

MAX_GROUPS = 128


def _limit(max_groups):
    if type(max_groups) is not int or not 1 <= max_groups <= MAX_GROUPS:
        raise ValueError("invalid group bound")


def _planner(planner):
    if (not isinstance(planner, dict)
            or not all(isinstance(k, str) and isinstance(v, str) for k, v in planner.items())
            or planner.get("full") not in ("true", "false")
            or planner.get("panel") not in ("true", "false")
            or planner.get("mutations") not in ("all", "changed")):
        raise ValueError("invalid planner outputs")
    if planner["full"] == "true" and (planner["panel"] != "true" or planner["mutations"] != "all"):
        raise ValueError("inconsistent full-run planner outputs")


def split_manifest(manifest, max_groups=1):
    """Return balanced, contiguous source-order slices, bounded by the caller.

    This is a count partition, not a duration estimate or a cost policy. An
    empty changed selection retains one empty group whose job must complete;
    it is not permission to skip an otherwise planned Panel check.
    """
    _limit(max_groups)
    receipts.manifest(manifest)
    names = manifest["cases"]
    count = min(max_groups, len(names)) if names else 1
    width, remainder = divmod(len(names), count)
    groups, offset = {}, 0
    for index in range(count):
        length = width + (index < remainder)
        groups["group-%03d" % (index + 1)] = names[offset:offset + length]
        offset += length
    return groups


def expected_manifest(source, chosen=None):
    """Derive names without importing/executing the runner source.

    ``source`` must be from the independently verified checkout and ``chosen``
    must be its independently obtained selector output (None means all,
    including a conservative changed-selector fallback). Provenance is the
    trusted caller's obligation, not established by a content hash.
    """
    result = mutation_audit.plan(source, chosen)
    receipts.manifest(result)
    return result


def build_plan(manifest, expected, planner, identity, max_groups=1):
    """Validate candidate against independent expectations, then split it.

    Neither global ``full=false`` nor an artifact-provided selection can
    narrow a mutation-specific ``all`` plan. The returned shape is exactly
    mutation_receipts.build_plan's existing contract.
    """
    _limit(max_groups)
    receipts.manifest(manifest)
    receipts.manifest(expected)
    if receipts.canonical(manifest) != receipts.canonical(expected):
        raise ValueError("candidate is not the independently expected manifest")
    return receipts.build_plan(expected, planner, identity, split_manifest(expected, max_groups))


def dispatch(event, manifest, expected, planner, identity=None, max_groups=1):
    """Choose a *local* path without altering the existing CI job plan.

    Non-PR callers retain the legacy all-cases path with no PR plan/identity;
    its existing aggregate CI verdict must still succeed. PR Panel skips
    remain skips only when Panel was not planned. All unrelated job outputs
    are copied unchanged. Unsupported/inconsistent input raises, not skips.
    """
    _limit(max_groups)
    _planner(planner)
    if not isinstance(event, str) or not event:
        raise ValueError("invalid event")
    saved = json.loads(receipts.canonical(planner))
    if event != "pull_request":
        if (planner["full"] != "true" or planner["mutations"] != "all"
                or planner["panel"] != "true" or identity is not None
                or manifest is not None or expected is not None):
            raise ValueError("non-PR event requires the existing full path")
        return {"version": 1, "path": "legacy-all", "planner": saved, "plan": None}
    if planner["panel"] == "false":
        if (planner["full"] != "false" or planner["mutations"] != "changed"
                or identity is not None or manifest is not None or expected is not None):
            raise ValueError("unexpected grouped input for a planned Panel skip")
        return {"version": 1, "path": "planned-skip", "planner": saved, "plan": None}
    plan = build_plan(manifest, expected, planner, identity, max_groups)
    return {"version": 1, "path": "grouped-pr", "planner": saved, "plan": plan}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", required=True)
    parser.add_argument("--planner", type=Path, required=True)
    parser.add_argument("--manifest", type=Path, help="candidate manifest to check")
    parser.add_argument("--source", type=Path, help="source from independently verified checkout")
    parser.add_argument("--selection", type=Path, help="trusted selector result: JSON list, or null for all")
    parser.add_argument("--identity", type=Path)
    parser.add_argument("--max-groups", type=int, default=1)
    args = parser.parse_args(argv)
    try:
        planner = receipts.read_json(args.planner)
        _planner(planner)
        active = args.event == "pull_request" and planner["panel"] == "true"
        if active:
            if not all((args.manifest, args.source, args.identity)):
                raise ValueError("grouped PR requires verified planning inputs")
            if planner["mutations"] == "changed" and args.selection is None:
                raise ValueError("changed plan requires an explicit trusted selector result")
            chosen = receipts.read_json(args.selection) if args.selection else None
            if chosen is not None and (not isinstance(chosen, list)
                    or not all(isinstance(n, str) for n in chosen)
                    or len(chosen) != len(set(chosen))):
                raise ValueError("invalid trusted selector result")
            if planner["mutations"] == "all" and chosen is not None:
                raise ValueError("all plan cannot use a selection")
            manifest = receipts.read_json(args.manifest)
            expected = expected_manifest(args.source.read_text(encoding="utf-8"), chosen)
            identity = receipts.read_json(args.identity)
        else:
            if any((args.manifest, args.source, args.selection, args.identity)):
                raise ValueError("non-grouped path cannot consume PR plan inputs")
            manifest = expected = identity = None
        result = dispatch(args.event, manifest, expected, planner, identity, args.max_groups)
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        return 0
    except (OSError, ValueError, TypeError, KeyError, SyntaxError) as error:
        # Do not echo file contents, source paths or untrusted service text.
        print("mutation partition: invalid input (" + type(error).__name__ + ")", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
