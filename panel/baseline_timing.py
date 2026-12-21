"""Opt-in, bounded unchanged-baseline timing; never execute or import mutations.

python3 panel/baseline_timing.py --go-bin /absolute/path/to/go
This diagnostic is not a CI pass, a benchmark of all cases, or a mutation run.
"""

import argparse
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "github.com/1mishots/mimas/panel/internal/config"
TEST = "TestLoadReadsSettingsAndTheDatabaseURLFile"


def tree_size(path):
    """Logical regular-file bytes, not allocated blocks or peak disk use."""
    files = [p for p in Path(path).rglob("*") if p.is_file() and not p.is_symlink()]
    return {"files": len(files), "logical_bytes": sum(p.stat().st_size for p in files)}


def copy_baseline(root, target):
    # Match the disposable source subset used by the current runner. No edit.
    for item in ("go.mod", "go.sum"):
        shutil.copyfile(root / item, target / item)
    for item in ("panel", "agent"):
        shutil.copytree(root / item, target / item,
                        ignore=shutil.ignore_patterns("*.py", "__pycache__"))


def passed_test(output):
    """Require explicit test and package PASS; no-test/skip is not evidence."""
    test_pass = package_pass = False
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            return False
        if not isinstance(event, dict):
            return False
        if event.get("Package") != PACKAGE:
            continue
        if event.get("Action") in ("fail", "skip"):
            return False
        if event.get("Action") == "pass":
            if event.get("Test") == TEST:
                test_pass = True
            elif "Test" not in event:
                package_pass = True
    return test_pass and package_pass


def bounded_run(command, *, cwd, env, text, capture_output, timeout):
    """A private POSIX process group: a timeout cannot leave Go children alive."""
    if os.name != "posix" or not text or not capture_output:
        raise ValueError("POSIX diagnostic only")
    with subprocess.Popen(command, cwd=cwd, env=env, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          start_new_session=True) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.communicate()
            raise
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def pilot(root, go, runs=2, timeout=300, runner=bounded_run):
    if type(runs) is not int or not 1 <= runs <= 3 or type(timeout) is not int or not 1 <= timeout <= 300:
        raise ValueError("invalid bounds")
    result = {"version": 1, "kind": "unchanged-config-baseline", "complete": False,
              "package": PACKAGE, "test": TEST, "trimpath": True, "runs": []}
    with tempfile.TemporaryDirectory(prefix="mimas-baseline-pilot-") as temporary:
        work = Path(temporary)
        cache = work / "cache"
        cache.mkdir(mode=0o700)
        result["disk_free_before_bytes"] = shutil.disk_usage(work).free
        result["cache_before"] = tree_size(cache)
        # Freeze the measured source subset once; concurrent documentation or
        # test-file edits in the caller's checkout cannot change iteration 2.
        seed = work / "seed"
        seed.mkdir(mode=0o700)
        before = time.monotonic()
        copy_baseline(root, seed)
        result["snapshot_copy_seconds"] = time.monotonic() - before
        result["snapshot"] = tree_size(seed)
        for index in range(runs):
            with tempfile.TemporaryDirectory(prefix="copy-", dir=work) as copied:
                target = Path(copied)
                before = time.monotonic()
                copy_baseline(seed, target)
                entry = {"iteration": index + 1, "copy_seconds": time.monotonic() - before,
                         "copied": tree_size(target)}
                env = {k: v for k, v in os.environ.items() if not k.startswith("MIMAS_")}
                env.update(GOCACHE=str(cache), GOFLAGS="-trimpath", GOTOOLCHAIN="local",
                           GOTELEMETRY="off", GOWORK="off", GOENV="off")
                before = time.monotonic()
                try:
                    command = [str(go), "test", "-json", "./panel/internal/config", "-run", "^" + TEST + "$", "-count=1"]
                    run = runner(command, cwd=target, env=env, text=True,
                                 capture_output=True, timeout=timeout)
                    entry["outcome"] = "pass" if run.returncode == 0 and passed_test(run.stdout) else "failed"
                except subprocess.TimeoutExpired:
                    entry["outcome"] = "timeout"
                entry["test_seconds"] = time.monotonic() - before
                entry["cache_after"] = tree_size(cache)
                entry["disk_free_after_bytes"] = shutil.disk_usage(work).free
                result["runs"].append(entry)
            # Continue only on the one actual, explicitly passed baseline.
            if entry["outcome"] != "pass":
                return result
        result["complete"] = True
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--go-bin", type=Path, required=True)
    parser.add_argument("--runs", type=int, choices=(1, 2, 3), default=2)
    parser.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args(argv)
    try:
        if not args.go_bin.is_absolute() or not args.go_bin.is_file():
            raise ValueError("go binary must be an absolute file")
        result = pilot(ROOT, args.go_bin, args.runs, args.timeout)
        print(json.dumps(result, indent=2))
        return 0 if result["complete"] else 1
    except (OSError, ValueError) as error:
        # Do not echo tool stderr, environment values, source contents or paths.
        print("baseline timing: could not measure (" + type(error).__name__ + ")", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
