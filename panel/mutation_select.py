"""Choose the panel mutations a pull request needs (used by mutation_check.py).

A case runs when the change touches its mutated file, a test file of its own
package, any other file of a module package its test package depends on
(`go list -deps -test`: implementation, embedded files, testdata, a file
deleted or renamed away from one of those directories), or the case itself
(new or edited in CASES). Test files of other packages are not built into
it and do not count. The end to
end package also follows the program it builds. Everything runs when the
change touches a file every panel test depends on (go.mod, go.sum,
migrations, dbtest, the test agent, CI), this selection or its tests, or
the runner part of mutation_check.py. A full CI run never selects: it runs
every case. Standard library only; tests in test_mutation_select.py.
"""

import ast
import json
import os
import posixpath
import subprocess

EVERYTHING_FILES = {"go.mod", "go.sum", "panel/mutation_select.py", "panel/test_mutation_select.py"}
EVERYTHING_PREFIXES = (".github/", "panel/migrations/", "panel/internal/dbtest/", "panel/internal/testagent/")
# Test packages that build and run another package as a program.
BUILDS = {"panel/e2e": ("panel/cmd/mimas-panel",)}
FILE_LISTS = ("GoFiles", "CgoFiles", "CFiles", "HFiles", "SFiles", "TestGoFiles", "XTestGoFiles", "EmbedFiles",
              "TestEmbedFiles", "XTestEmbedFiles", "IgnoredGoFiles", "IgnoredOtherFiles", "OtherFiles")


def changed_paths(root, base):
    """Every path the change touches since the merge base of base and HEAD;
    both paths of a rename or copy. Raises on any git error."""
    out = subprocess.run(["git", "diff", "-z", "--name-status", "-M", base + "...HEAD"], cwd=root, check=True,
                         capture_output=True).stdout.decode("utf-8")
    fields = [f for f in out.split("\0")]
    if fields and fields[-1] == "":
        fields.pop()
    paths, i = [], 0
    while i < len(fields):
        width = 2 if fields[i][:1] in ("R", "C") else 1
        paths.extend(fields[i + 1:i + 1 + width])
        i += 1 + width
    return paths


def _is_data(node):
    return not any(isinstance(n, (ast.Call, ast.Lambda, ast.Await, ast.Yield, ast.NamedExpr)) for n in ast.walk(node))


def _plain_target(t):
    return isinstance(t, ast.Name) or (isinstance(t, ast.Tuple) and all(isinstance(e, ast.Name) for e in t.elts))


def cases_from_source(source):
    """CASES of a mutation_check.py source, read without running the file:
    only plain top-level assignments of data are evaluated."""
    tree = ast.parse(source)
    body = [n for n in tree.body if isinstance(n, ast.Assign) and all(_plain_target(t) for t in n.targets)
            and _is_data(n.value)]
    scope = {}
    exec(compile(ast.Module(body=body, type_ignores=[]), "<cases>", "exec"), {"__builtins__": {}}, scope)
    return [tuple(c) for c in scope.get("CASES", [])]


def runner_shape(source):
    """The file without the CASES list (and without comments): a change here
    is a change of the runner, not of the list."""
    tree = ast.parse(source)
    tree.body = [n for n in tree.body
                 if not (isinstance(n, ast.Assign) and any(getattr(t, "id", None) == "CASES" for t in n.targets))]
    return ast.dump(tree, include_attributes=False)


def parse_go_list(stream, root):
    """Files and directories of the module's packages in `go list -json` output."""
    root = os.path.abspath(root)
    files, dirs = set(), set()
    decoder, i = json.JSONDecoder(), 0
    while True:
        while i < len(stream) and stream[i].isspace():
            i += 1
        if i >= len(stream):
            break
        pkg, i = decoder.raw_decode(stream, i)
        directory = os.path.abspath(pkg.get("Dir", ""))
        if pkg.get("Standard") or not (directory == root or directory.startswith(root + os.sep)):
            continue
        rel = os.path.relpath(directory, root).replace(os.sep, "/")
        dirs.add(rel)
        for key in FILE_LISTS:
            for name in pkg.get(key) or ():
                files.add(posixpath.join(rel, name))
    return files, dirs


def go_deps(root, go):
    cache = {}

    def deps(package):
        if package not in cache:
            out = subprocess.run([go, "list", "-deps", "-test", "-json", "./" + package], cwd=root, check=True,
                                 capture_output=True, text=True).stdout
            cache[package] = parse_go_list(out, root)
        return cache[package]
    return deps


def _touches(path, files, dirs, own):
    # A _test.go file of another package is never built into this one.
    if path.endswith("_test.go") and posixpath.dirname(path) != own:
        return False
    if path in files or posixpath.dirname(path) in dirs:
        return True
    return any(path.startswith(d + "/testdata/") for d in dirs)


def select(cases, paths, deps, base_cases, runner_changed):
    """(names to run, or None for all of them; reason)."""
    if runner_changed:
        return None, "the mutation runner changed"
    for path in paths:
        if path in EVERYTHING_FILES or path.startswith(EVERYTHING_PREFIXES):
            return None, "shared file " + path
    known = set(base_cases)
    names = set()
    for case in cases:
        name, package, filename = case[0], case[1], case[2]
        if case not in known:
            names.add(name)
            continue
        mutated = posixpath.normpath(posixpath.join(package, filename))
        files, dirs = set(), set()
        for target in (package,) + BUILDS.get(package, ()):
            f, d = deps(target)
            files |= f
            dirs |= d
        if any(p == mutated or _touches(p, files, dirs, package) for p in paths):
            names.add(name)
    return names, "%d of %d cases touched by the change" % (len(names), len(cases))


def select_from_git(root, base, cases, go):
    head_source = open(os.path.join(root, "panel", "mutation_check.py"), encoding="utf-8").read()
    merge_base = subprocess.run(["git", "merge-base", base, "HEAD"], cwd=root, check=True, capture_output=True,
                                text=True).stdout.strip()
    shown = subprocess.run(["git", "show", merge_base + ":panel/mutation_check.py"], cwd=root, capture_output=True)
    if shown.returncode != 0:
        return None, "no mutation_check.py at the base"
    base_source = shown.stdout.decode("utf-8")
    runner_changed = runner_shape(base_source) != runner_shape(head_source)
    return select(cases, changed_paths(root, base), go_deps(root, go), cases_from_source(base_source), runner_changed)
