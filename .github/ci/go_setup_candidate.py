"""Preferred-toolchain snapshot check, also used by the draft Panel setup gate.

Only an independently trusted, already installed Linux Go distribution may be
probed. No installer, network provider, cache operation, Go build or workflow
change is implemented by this module. Snapshot JSON establishes consistency, not origin.
"""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile

LIMIT = 16384
VERSION = re.compile(r"1\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
ENV_KEYS = {"GOVERSION", "GOROOT", "GOTOOLCHAIN", "GOENV", "GOWORK"}
SNAPSHOT_KEYS = {"version", "module_sha256", "minimum", "preferred", "go_version", "env"}
# Deliberately do not inspect/copy the parent environment (credentials included).
PROBE_ENV = {"PATH": "/usr/bin:/bin", "GOENV": "off", "GOWORK": "off",
             "GOTOOLCHAIN": "local", "GOTELEMETRY": "off", "GOPROXY": "off",
             "GOSUMDB": "off", "GOFLAGS": "", "GOVCS": "*:off"}


def object_keys(value, keys):
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError("unexpected object shape")


def version_number(value):
    if not isinstance(value, str) or not VERSION.fullmatch(value):
        raise ValueError("expected a stable exact Go 1.x.y version")
    return tuple(map(int, value.split(".")))


def contract(source):
    """Strict extractor for the trusted repository's stable-version directives.

    This is not a full go.mod parser. Unsupported/missing/duplicate directives
    fail closed; source syntax validity remains the normal Go tooling's job.
    """
    if not isinstance(source, str) or len(source.encode("utf-8")) > LIMIT or "/*" in source:
        raise ValueError("unsupported module input")
    directives = {}
    for line in source.splitlines():
        words = line.split("//", 1)[0].split()
        if words and words[0] in ("go", "toolchain"):
            if len(words) != 2 or words[0] in directives:
                raise ValueError("missing, malformed or duplicate directive")
            directives[words[0]] = words[1]
    if set(directives) != {"go", "toolchain"} or not directives["toolchain"].startswith("go"):
        raise ValueError("both minimum and preferred toolchain are required")
    minimum, preferred = directives["go"], directives["toolchain"][2:]
    if version_number(preferred) < version_number(minimum):
        raise ValueError("preferred toolchain is below minimum")
    return {"module_sha256": hashlib.sha256(source.encode("utf-8")).hexdigest(),
            "minimum": minimum, "preferred": preferred}


def direct_root(value):
    """Require an explicit canonical Linux installation root, not toolchain@."""
    if (not isinstance(value, str) or not value.startswith("/") or value.startswith("//")
            or any(ord(c) < 32 or ord(c) == 127 for c in value)
            or value != str(PurePosixPath(value)) or ".." in PurePosixPath(value).parts
            or any(p.startswith("toolchain@") for p in PurePosixPath(value).parts)):
        raise ValueError("expected a direct absolute installation root")
    return value


def validate_snapshot(source, expected_root, snapshot):
    required = contract(source)
    root = direct_root(expected_root)
    object_keys(snapshot, SNAPSHOT_KEYS)
    if type(snapshot["version"]) is not int or snapshot["version"] != 1:
        raise ValueError("unsupported snapshot version")
    if any(snapshot[key] != value for key, value in required.items()):
        raise ValueError("snapshot is not bound to this module contract")
    env = snapshot["env"]
    object_keys(env, ENV_KEYS)
    if (env["GOVERSION"] != "go" + required["preferred"]
            or env["GOROOT"] != root or env["GOTOOLCHAIN"] != "local"
            or env["GOENV"] != "" or env["GOWORK"] != "off"):
        raise ValueError("wrong effective version, root or switching policy")
    # GOENV=off is reported as an empty value by the probed Go command.
    line = snapshot["go_version"]
    if (not isinstance(line, str) or not re.fullmatch(
            r"go version go" + re.escape(required["preferred"]) + r" linux/[a-z0-9_]+", line)):
        raise ValueError("version command and environment differ")
    return snapshot


def validate_pair(source, expected_root, before, after):
    validate_snapshot(source, expected_root, before)
    validate_snapshot(source, expected_root, after)
    if before != after:
        raise ValueError("toolchain snapshot changed across the boundary")
    return {"version": 1, "consistent": True, **contract(source)}


def strict_json(source):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result
    def invalid(_):
        raise ValueError("invalid JSON constant")
    return json.loads(source, object_pairs_hook=pairs, parse_constant=invalid)


def bounded_read(path):
    with Path(path).open("rb") as stream:
        data = stream.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError("input exceeds limit")
    return data.decode("utf-8")


def probe(source, expected_root, runner=subprocess.run):
    """Two timeout-bounded, size-checked commands on a trusted local binary.

    This forcibly selects local mode in a sterile environment. It verifies a
    candidate invocation, NOT what setup-go used earlier or cache provenance.
    The trusted executable is not sandboxed; output bounds are checked after
    capture, not a limit against a hostile process producing unlimited output.
    """
    required = contract(source)
    root = direct_root(expected_root)
    if str(Path(root).resolve(strict=True)) != root:
        raise ValueError("installation root must be canonical")
    executable = Path(root) / "bin/go"
    if not executable.is_file() or str(executable.resolve(strict=True)) != str(executable):
        raise ValueError("expected the direct installed Go binary")
    def run(arguments, cwd):
        result = runner([str(executable), *arguments], cwd=cwd,
                        env=dict(PROBE_ENV), capture_output=True, timeout=10, check=False)
        if (result.returncode != 0 or result.stderr or not isinstance(result.stdout, bytes)
                or len(result.stdout) > LIMIT):
            raise ValueError("local probe failed")
        return result.stdout.decode("utf-8")
    # Do not let a parent go.work/go.mod participate. No module/cache is read.
    with tempfile.TemporaryDirectory(prefix="mimas-go-setup-") as cwd:
        version_line = run(["version"], cwd).strip()
        env = strict_json(run(["env", "-json", *sorted(ENV_KEYS)], cwd))
    snapshot = {"version": 1, **required, "go_version": version_line, "env": env}
    return validate_snapshot(source, root, snapshot)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("snapshot", "compare"))
    parser.add_argument("--module", type=Path, required=True)
    parser.add_argument("--go-root", required=True)
    parser.add_argument("--before", type=Path)
    parser.add_argument("--after", type=Path)
    args = parser.parse_args(argv)
    try:
        source = bounded_read(args.module)
        if args.command == "snapshot":
            if args.before is not None or args.after is not None:
                raise ValueError("snapshot does not consume captured evidence")
            result = probe(source, args.go_root)
        else:
            if args.before is None or args.after is None:
                raise ValueError("compare requires both snapshots")
            result = validate_pair(source, args.go_root,
                                   strict_json(bounded_read(args.before)),
                                   strict_json(bounded_read(args.after)))
        print(json.dumps(result, sort_keys=True, indent=2, allow_nan=False))
        return 0
    except (OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired) as error:
        # Do not reveal raw subprocess errors, paths, captured output or service text.
        print("Go setup candidate: invalid input (" + type(error).__name__ + ")", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
