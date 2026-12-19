"""Render one go test -json stream and require two completed A2 archive tests."""

import json
import sys

PACKAGE = "github.com/1mishots/mimas/panel/e2e"
REQUIRED = ("TestA2Lifecycle", "TestRecoveryFromTheSameBackupTwice")
LIFECYCLE = ("start", "run", "pass", "skip", "fail")


def check(lines, output):
    events = []
    problems = []
    for number, line in enumerate(lines, 1):
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            event = None
        if not (line.endswith("\n") and isinstance(event, dict) and isinstance(event.get("Action"), str)):
            problems.append(f"invalid or incomplete go test JSON on line {number}")
            print(line, end="", file=output, flush=True)
            continue
        if isinstance(event.get("Output"), str):
            print(event["Output"], end="", file=output, flush=True)
        test, action = event.get("Test"), event["Action"]
        if event.get("Package") == PACKAGE and (test is None or test in REQUIRED) and action in LIFECYCLE:
            events.append((test, action))

    package = [action for test, action in events if test is None]
    if package != ["start", "pass"] or events[0] != (None, "start") or events[-1] != (None, "pass"):
        problems.append(f"{PACKAGE}: expected one complete passing package run, got {package}")
    for required in REQUIRED:
        actions = [action for test, action in events if test == required]
        if actions != ["run", "pass"]:
            problems.append(f"{required}: expected run then pass, got {actions}")
    return problems


def main():
    problems = check(sys.stdin, sys.stdout)
    for problem in problems:
        print("A2 E2E: " + problem, file=sys.stderr)
    if problems:
        return 1
    print("A2 E2E: both mandatory archive tests passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
