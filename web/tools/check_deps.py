#!/usr/bin/env python3
"""Checks the UI's npm dependencies against ADR-0022 п. 3 (and ADR-0031).

1. Every direct dependency in web/package.json is in
   web/approved-dependencies.txt, with an exact version.
2. Every approved name cites an accepted ADR that names the package.
3. The lockfile's root entry matches package.json (npm ci refuses a
   mismatch too); every package comes from the npm registry with an
   integrity hash.
4. Every package of the lockfile, direct or transitive, has a row in
   web/DEPENDENCIES.md (name, version, licence), and no other rows.
5. web/.npmrc turns install scripts off.

`--write` regenerates the table of web/DEPENDENCIES.md from the lockfile,
keeping the date of rows whose version did not change."""
import datetime
import json
import re
import sys
from pathlib import Path

EXACT = re.compile(r"^\d+\.\d+\.\d+$")
APPROVED_LINE = re.compile(r"^(@?[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)?)\s+ADR-(\d{4})$")
ROW = re.compile(r"^\| `([^`]+)` \| ([^ |]+) \| ([^|]+?) \| ([^|]+?) \| (\d{4}-\d{2}-\d{2}) \|$")
BEGIN, END = "<!-- deps:begin -->", "<!-- deps:end -->"
REGISTRY = "https://registry.npmjs.org/"


class Failure(Exception):
    pass


def approved(web: Path, adr_dir: Path) -> dict:
    names = {}
    for n, line in enumerate((web / "approved-dependencies.txt").read_text(encoding="utf-8").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = APPROVED_LINE.match(line)
        if not m:
            raise Failure(f"approved-dependencies.txt:{n}: expected '<name> ADR-NNNN', got {line!r}")
        name, number = m.group(1), m.group(2)
        docs = sorted(adr_dir.glob(f"{number}-*.md"))
        if len(docs) != 1:
            raise Failure(f"approved-dependencies.txt:{n}: {name}: ADR-{number} does not exist")
        text = docs[0].read_text(encoding="utf-8")
        status = re.search(r"^- \*\*Статус:\*\* (\S+)", text, re.M)
        if not status or status.group(1) != "accepted":
            raise Failure(f"approved-dependencies.txt:{n}: {name}: ADR-{number} is not accepted")
        if f"`{name}`" not in text:
            raise Failure(f"approved-dependencies.txt:{n}: {name}: ADR-{number} does not name this package")
        names[name] = number
    return names


def direct(web: Path) -> dict:
    pkg = json.loads((web / "package.json").read_text(encoding="utf-8"))
    out = {}
    for section in ("dependencies", "devDependencies"):
        out.update(pkg.get(section, {}))
    for other in ("optionalDependencies", "peerDependencies", "bundleDependencies", "bundledDependencies"):
        if pkg.get(other):
            raise Failure(f"package.json: {other} is not used; declare dependencies or devDependencies")
    return out


def lock_packages(web: Path) -> tuple:
    lock = json.loads((web / "package-lock.json").read_text(encoding="utf-8"))
    if lock.get("lockfileVersion") != 3:
        raise Failure("package-lock.json: lockfileVersion must be 3")
    packages = lock["packages"]
    root = packages[""]
    rows = {}
    for key, entry in packages.items():
        if not key:
            continue
        if entry.get("link"):
            raise Failure(f"package-lock.json: {key} is a link, not a registry package")
        name = key.rsplit("node_modules/", 1)[1]
        resolved, integrity = entry.get("resolved", ""), entry.get("integrity", "")
        if not resolved.startswith(REGISTRY) or not integrity.startswith("sha512-"):
            raise Failure(f"package-lock.json: {name} is not from {REGISTRY} with an integrity hash")
        rows[(name, entry["version"])] = (entry.get("license") or "UNKNOWN", entry.get("dev", False))
    return root, rows


def table_rows(text: str) -> dict:
    if text.count(BEGIN) != 1 or text.count(END) != 1:
        raise Failure("DEPENDENCIES.md: the table markers are missing")
    body = text.split(BEGIN, 1)[1].split(END, 1)[0]
    rows = {}
    for line in body.strip().splitlines()[2:]:
        m = ROW.match(line.strip())
        if not m:
            raise Failure(f"DEPENDENCIES.md: bad row {line!r}")
        name, version, licence, how, date = m.groups()
        datetime.date.fromisoformat(date)
        rows[(name, version)] = (licence.strip(), how.strip(), date)
    return rows


def how(name: str, dev: bool, approved_names: dict, direct_names: dict) -> str:
    if name in direct_names:
        return f"прямая, ADR-{approved_names[name]}"
    return "транзитивная" + (", сборка и тесты" if dev else ", в UI")


def render(lock_rows: dict, approved_names: dict, direct_names: dict, old: dict, today: str) -> str:
    lines = ["| Пакет | Версия | Лицензия | Как попал | Дата |", "|---|---|---|---|---|"]
    for (name, version) in sorted(lock_rows):
        licence, dev = lock_rows[(name, version)]
        date = old.get((name, version), (None, None, today))[2]
        lines.append(f"| `{name}` | {version} | {licence} | {how(name, dev, approved_names, direct_names)} | {date} |")
    return "\n".join(lines)


def check(web: Path, adr_dir: Path, write: bool = False, today: str = "") -> None:
    npmrc = (web / ".npmrc").read_text(encoding="utf-8").splitlines() if (web / ".npmrc").exists() else []
    if "ignore-scripts=true" not in [line.strip() for line in npmrc]:
        raise Failure(".npmrc: ignore-scripts=true is required (ADR-0022 п. 3)")
    approved_names = approved(web, adr_dir)
    direct_names = direct(web)
    for name, version in direct_names.items():
        if name not in approved_names:
            raise Failure(f"package.json: {name} is not in approved-dependencies.txt (a new package needs an accepted ADR)")
        if not EXACT.match(version):
            raise Failure(f"package.json: {name} must have an exact version, not {version!r}")
    root, lock_rows = lock_packages(web)
    locked = {}
    for section in ("dependencies", "devDependencies"):
        locked.update(root.get(section, {}))
    if locked != direct_names:
        raise Failure("package-lock.json does not match package.json: run npm install and commit the lockfile")
    for name, version in direct_names.items():
        if (name, version) not in lock_rows:
            raise Failure(f"package-lock.json: {name}@{version} is not locked")
    doc = web / "DEPENDENCIES.md"
    text = doc.read_text(encoding="utf-8")
    old = table_rows(text)
    if write:
        table = render(lock_rows, approved_names, direct_names, old, today or datetime.date.today().isoformat())
        head, rest = text.split(BEGIN, 1)
        doc.write_text(head + BEGIN + "\n" + table + "\n" + END + rest.split(END, 1)[1], encoding="utf-8")
        return
    for key in sorted(set(lock_rows) | set(old)):
        if key not in old:
            raise Failure(f"DEPENDENCIES.md: no row for {key[0]} {key[1]} (run tools/check_deps.py --write)")
        if key not in lock_rows:
            raise Failure(f"DEPENDENCIES.md: {key[0]} {key[1]} is not in the lockfile")
        if old[key][0] != lock_rows[key][0]:
            raise Failure(f"DEPENDENCIES.md: licence of {key[0]} {key[1]} is {lock_rows[key][0]}, not {old[key][0]}")


def main(argv: list) -> int:
    web = Path(__file__).resolve().parent.parent
    try:
        check(web, web.parent / "docs" / "adr", write="--write" in argv)
    except Failure as e:
        print(f"dependency check failed: {e}", file=sys.stderr)
        return 1
    print("dependencies match ADR-0022 and the registry")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
