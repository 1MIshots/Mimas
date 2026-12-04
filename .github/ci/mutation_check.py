"""Weaken the CI scripts only in disposable copies; each must fail its tests.

Run from the repository root: python3 .github/ci/mutation_check.py
Covers the change classifier, the ci-result verdict, the documentation
checks, the panel mutation selection and the shape of the workflow.
"""

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CI, SELECT, WORKFLOW = ".github/ci", "panel", ".github/workflows/ci.yml"
TESTS = {CI: ["python3", "-m", "unittest", "discover", "-s", ".github/ci", "-p", "test_*.py"],
         SELECT: ["python3", "-m", "unittest", "discover", "-s", "panel", "-p", "test_mutation_select.py"]}

# (name, file, anchor, replacement, test suite)
CASES = [
    # The classifier is conservative.
    ("an unknown path runs everything", CI + "/changes.py",
     'return full_plan("unknown path " + path, exists)', "continue", CI),
    ("go.mod runs everything", CI + "/changes.py", 'FULL_FILES = {"go.mod", ', "FULL_FILES = {", CI),
    ("go.sum runs everything", CI + "/changes.py", '"go.sum", ".gitattributes",', '".gitattributes",', CI),
    ("the mutation selection runs everything", CI + "/changes.py",
     '"panel/mutation_select.py", "panel/test_mutation_select.py"}', "}", CI),
    ("workflows run everything", CI + "/changes.py", 'FULL_PREFIXES = (".github/",)', 'FULL_PREFIXES = ("-",)', CI),
    ("an empty change runs everything", CI + "/changes.py", 'return full_plan("empty change set", exists)',
     "pass", CI),
    ("an unreadable change runs everything", CI + "/changes.py",
     'if status[:1] not in ("A", "C", "D", "M", "R", "T")', "if False", CI),
    ("both paths of a rename count", CI + "/changes.py", "for path in entry[1:]:", "for path in entry[-1:]:", CI),
    ("other events run everything", CI + "/changes.py", 'if event != "pull_request":', "if False:", CI),
    ("a pull request needs its commits", CI + "/changes.py", "if not base or not head:", "if False:", CI),
    ("migrations run every panel mutation", CI + "/changes.py",
     'PANEL_SHARED = ("panel/migrations/", ', "PANEL_SHARED = (", CI),
    ("shared test tools run every panel mutation", CI + "/changes.py",
     '"panel/internal/dbtest/", "panel/internal/testagent/")', ")", CI),
    ("API contracts run the UI", CI + "/changes.py", '("api", "httpapi", "auth", "config", "server", "page", "webui")',
     '("httpapi", "webui")', CI),
    ("the package that embeds the UI runs the UI", CI + "/changes.py", '"page", "webui")', '"page")', CI),
    ("UI files run the UI", CI + "/changes.py", "                ui_touched = True\n                jobs.update",
     "                jobs.update", CI),
    ("UI only with a UI project", CI + "/changes.py", "if ui_touched and exists(UI_PROJECT):", "if ui_touched:", CI),
    ("spike checks", CI + "/changes.py", '"a0-02-channel": {"nginx", "channel"},', "", CI),
    ("a full plan runs every mutation", CI + "/changes.py", 'mutations="all", go_packages="./..."',
     'mutations="changed", go_packages="./..."', CI),
    ("git errors are not hidden", CI + "/changes.py", "cwd=cwd, check=True,", "cwd=cwd, check=False,", CI),
    # The verdict never reports a false success.
    ("changes must succeed", CI + "/verdict.py", 'if changes.get("result") != "success":', "if False:", CI),
    ("a needed job must succeed", CI + "/verdict.py", "if result != \"success\":", 'if result == "failure":', CI),
    ("an unplanned job must be skipped", CI + "/verdict.py", 'elif result != "skipped":', "elif False:", CI),
    ("every job is reported", CI + "/verdict.py", "if missing:", "if False:", CI),
    ("no unknown jobs", CI + "/verdict.py", "if unknown:", "if False:", CI),
    ("plan keys are checked", CI + "/verdict.py", 'if plan.get(key) not in ("true", "false"):', "if False:", CI),
    ("a full plan with every mutation", CI + "/verdict.py",
     'if plan.get("full") == "true" and plan.get("mutations") != "all":', "if False:", CI),
    # The documentation checks.
    ("missing files", CI + "/check_docs.py", "if not os.path.exists(resolved):", "if False:", CI),
    ("missing headings", CI + "/check_docs.py", "if unquote(fragment).lower() not in cache[resolved]:", "if False:", CI),
    ("duplicate headings", CI + "/check_docs.py", 'out.add(base if n == 0 else "%s-%d" % (base, n))', "out.add(base)",
     CI),
    ("code is skipped", CI + "/check_docs.py", "        if fence is None:\n            yield", "        if True:\n            yield",
     CI),
    ("conflict markers", CI + "/check_docs.py", "if line.startswith(MARKERS)]", "if False]", CI),
    # The workflow keeps its shape.
    ("ci-result always runs", WORKFLOW, "  ci-result:\n    if: always()\n", "  ci-result:\n", CI),
    ("ci-result waits for every job", WORKFLOW, "needs: [changes, docs, lint,", "needs: [changes, lint,", CI),
    ("tags are never cancelled", WORKFLOW, "github.event_name == 'pull_request' || (github.event_name == 'push' && "
     "github.ref == 'refs/heads/main')", "true", CI),
    ("manual runs and tags get a group of their own", WORKFLOW, "format('run-{0}', github.run_id)",
     "format('{0}-{1}', github.event_name, github.ref)", CI),
    ("commits of main share a group", WORKFLOW, "&& 'main' ||", "&& format('main-{0}', github.run_id) ||", CI),
    ("commits of a pull request share a group", WORKFLOW, "format('pr-{0}', github.event.pull_request.number)",
     "format('pr-{0}', github.run_id)", CI),
    # The expression evaluator the concurrency tests rely on.
    ("|| returns its first truthy operand", CI + "/expr.py", "v = v if truthy(v) else w", "v = w", CI),
    ("&& returns its first falsy operand", CI + "/expr.py", "v = w if truthy(v) else v", "v = w", CI),
    ("strings compare without case", CI + "/expr.py", "return a.lower() == b.lower()", "return a == b", CI),
    # The panel mutation selection.
    ("a dependency change selects", SELECT + "/mutation_select.py",
     "if any(p == mutated or _touches(p, files, dirs, package) for p in paths):", "if any(p == mutated for p in paths):",
     SELECT),
    ("own tests select", SELECT + "/mutation_select.py",
     'if path.endswith("_test.go") and posixpath.dirname(path) != own:', 'if path.endswith("_test.go"):', SELECT),
    ("a new case selects itself", SELECT + "/mutation_select.py", "        if case not in known:", "        if False:",
     SELECT),
    ("a deleted file selects by directory", SELECT + "/mutation_select.py",
     "if path in files or posixpath.dirname(path) in dirs:", "if path in files:", SELECT),
    ("testdata selects", SELECT + "/mutation_select.py",
     'return any(path.startswith(d + "/testdata/") for d in dirs)', "return False", SELECT),
    ("the end to end test follows its program", SELECT + "/mutation_select.py",
     'BUILDS = {"panel/e2e": ("panel/cmd/mimas-panel",)}', "BUILDS = {}", SELECT),
    ("shared files select everything", SELECT + "/mutation_select.py",
     'EVERYTHING_PREFIXES = (".github/", "panel/migrations/",', 'EVERYTHING_PREFIXES = (".github/",', SELECT),
    ("a runner change selects everything", SELECT + "/mutation_select.py", "    if runner_changed:\n",
     "    if False:\n", SELECT),
    ("both paths of a renamed file", SELECT + "/mutation_select.py", "paths.extend(fields[i + 1:i + 1 + width])",
     "paths.extend(fields[i + width:i + 1 + width])", SELECT),
    ("only module packages", SELECT + "/mutation_select.py",
     'if pkg.get("Standard") or not (directory == root or directory.startswith(root + os.sep)):',
     'if pkg.get("Standard"):', SELECT),
]


def main():
    caught, survived = 0, []
    for name, filename, anchor, replacement, suite in CASES:
        with tempfile.TemporaryDirectory(prefix="mimas-ci-mutation-") as directory:
            target = Path(directory)
            # test_check_docs also reads the repository's own documents.
            for part in (".github", "agent", "docs", "panel", "web", "CHANGELOG.md", "README.md", "CLAUDE.md"):
                src, dst = ROOT / part, target / part
                if src.is_dir():
                    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("node_modules"))
                else:
                    shutil.copyfile(src, dst)
            path = target / filename
            source = path.read_text(encoding="utf-8")
            if source.count(anchor) != 1:
                raise SystemExit("nonunique or missing anchor: " + name)
            baseline = subprocess.run(TESTS[suite], cwd=target, capture_output=True, text=True)
            if baseline.returncode:
                raise SystemExit("baseline failed for " + name + "\n" + baseline.stdout + baseline.stderr)
            path.write_text(source.replace(anchor, replacement), encoding="utf-8", newline="\n")
            result = subprocess.run(TESTS[suite], cwd=target, capture_output=True, text=True)
            output = result.stdout + result.stderr
            if result.returncode == 0 or ("FAIL:" not in output and "ERROR:" not in output):
                survived.append(name)
                print("SURVIVED: " + name + "\n" + output[-2000:], flush=True)
                continue
            caught += 1
            print("CAUGHT " + name, flush=True)
    print("%d/%d CI script mutations caught" % (caught, len(CASES)))
    if survived:
        raise SystemExit("surviving mutations:\n" + "\n".join(survived))


if __name__ == "__main__":
    sys.exit(main())
