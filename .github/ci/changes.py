"""Decide which CI jobs a change needs.

    python3 .github/ci/changes.py --event EVENT --ref REF [--base SHA --head SHA]

prints `key=value` lines for $GITHUB_OUTPUT. Conservative by design: a push
to main, a tag, a manual run, any event other than a pull request, an empty
or unreadable diff, a shared file (go.mod, go.sum, workflows, CI scripts,
.gitattributes) and any path this file does not know run everything.
Only a pull request whose every path is known gets a narrower run.
Standard library only; the tests are next to it (test_changes.py).
"""

import argparse
import os
import subprocess
import sys

# One key per job that may be skipped; ci-result checks the same list.
JOB_KEYS = ("docs", "lint", "go", "panel", "xray", "nginx", "restore", "shell", "channel", "journal", "ui")

# Paths whose change runs everything; the mutation selection is checked by
# the full set it would otherwise narrow.
FULL_FILES = {"go.mod", "go.sum", ".gitattributes", "panel/mutation_select.py", "panel/test_mutation_select.py"}
FULL_PREFIXES = (".github/",)

# Panel paths that every panel test and mutation depends on.
PANEL_SHARED = ("panel/migrations/", "panel/internal/dbtest/", "panel/internal/testagent/")

# Panel packages that make the API the UI talks to: its routes, handlers,
# errors, sessions, paging and settings.
UI_CONTRACTS = tuple("panel/internal/%s/" % p for p in ("api", "httpapi", "auth", "config", "server", "page", "webui"))
UI_PROJECT = "web/package.json"  # the UI exists once this file does

# Spikes with checks of their own besides `go test`.
SPIKE_JOBS = {
    "a0-01-engine": {"xray", "shell"},
    "a0-02-channel": {"nginx", "channel"},
    "a0-06-journal": {"journal"},
    "a0-06-restore": {"restore"},
}


def git_changes(base, head, cwd=None):
    """[(status, path[, new path])] between the merge base of base and head,
    and head. Renames and copies keep both paths. Raises on any git error."""
    out = subprocess.run(["git", "diff", "-z", "--name-status", "-M", base + "..." + head],
                         cwd=cwd, check=True, capture_output=True).stdout.decode("utf-8")
    fields = out.split("\0")
    if fields and fields[-1] == "":
        fields.pop()
    entries, i = [], 0
    while i < len(fields):
        status = fields[i]
        width = 2 if status[:1] in ("R", "C") else 1
        entries.append((status, *fields[i + 1:i + 1 + width]))
        i += 1 + width
    return entries


def empty_plan():
    plan = {k: "false" for k in JOB_KEYS}
    plan.update(full="false", mutations="changed", go_packages="", reason="")
    return plan


def full_plan(reason, exists):
    plan = {k: "true" for k in JOB_KEYS}
    # Without a UI project there is nothing to build; that is not a skip of
    # a needed check (ci-result compares with this plan).
    plan["ui"] = "true" if exists(UI_PROJECT) else "false"
    plan.update(full="true", mutations="all", go_packages="./...", reason=reason)
    return plan


def classify(entries, exists=os.path.exists):
    """The plan for a pull request with these changes."""
    if not entries:
        return full_plan("empty change set", exists)
    plan, trees, why = empty_plan(), [], []
    ui_touched = False
    for entry in entries:
        status = entry[0]
        if status[:1] not in ("A", "C", "D", "M", "R", "T") or len(entry) != (3 if status[:1] in ("R", "C") else 2):
            return full_plan("unreadable change %r" % (entry,), exists)
        for path in entry[1:]:
            if path in FULL_FILES or path.startswith(FULL_PREFIXES):
                return full_plan("shared file " + path, exists)
            jobs = set()
            if path.endswith(".sh"):
                jobs.add("shell")
            if path.endswith(".md"):
                jobs.add("docs")
            elif path.startswith("docs/") or path == ".gitignore":
                jobs.add("docs")
            elif path.startswith("panel/"):
                jobs.add("panel")
                if path.endswith(".go") or path.startswith("panel/migrations/"):
                    jobs.add("lint")
                if path.startswith(PANEL_SHARED):
                    plan["mutations"] = "all"
                    why.append("shared panel file " + path)
                if path.startswith(UI_CONTRACTS):
                    ui_touched = True
            elif path.startswith("web/"):
                ui_touched = True
                jobs.update({"panel", "lint"})  # the panel embeds the built UI
            elif path.startswith("installer/"):
                jobs.update({"lint", "go"})
                trees.append("./installer/...")
            elif path.startswith("agent/"):
                jobs.update({"lint", "go"})
                trees.append("./agent/...")
            elif path.startswith("spikes/") and path.count("/") >= 2:
                spike = path.split("/")[1]
                jobs.update({"lint", "go"} | SPIKE_JOBS.get(spike, set()))
                trees.append("./spikes/%s/..." % spike)
            elif not jobs:
                return full_plan("unknown path " + path, exists)
            for job in jobs:
                plan[job] = "true"
    if ui_touched and exists(UI_PROJECT):
        plan["ui"] = "true"
    plan["go_packages"] = " ".join(sorted(set(trees)))
    plan["reason"] = "; ".join(why) or "pull request: only the parts it touches"
    return plan


def plan_for_event(event, ref, base, head, exists=os.path.exists, cwd=None):
    if event != "pull_request":
        return full_plan("%s on %s" % (event, ref), exists)
    if not base or not head:
        return full_plan("pull request without base or head", exists)
    return classify(git_changes(base, head, cwd=cwd), exists)


def main(argv):
    p = argparse.ArgumentParser()
    p.add_argument("--event", required=True)
    p.add_argument("--ref", default="")
    p.add_argument("--base", default="")
    p.add_argument("--head", default="")
    a = p.parse_args(argv)
    plan = plan_for_event(a.event, a.ref, a.base, a.head)
    for key in JOB_KEYS + ("full", "mutations", "go_packages", "reason"):
        print("%s=%s" % (key, plan[key].replace("\n", " ")))


if __name__ == "__main__":
    main(sys.argv[1:])
