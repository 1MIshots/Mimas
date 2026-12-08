"""Scenarios of ADR-0022 for the dependency order (1, 2, 4) on a small
copy of web/: each test breaks one thing and expects the check to refuse."""
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import check_deps

REG = "https://registry.npmjs.org/"


def lock_entry(name, version, licence="MIT", dev=False):
    e = {"version": version, "resolved": f"{REG}{name}/-/x-{version}.tgz", "integrity": "sha512-abc", "license": licence}
    if dev:
        e["dev"] = True
    return e


class Fixture:
    def __init__(self):
        self.dir = Path(tempfile.mkdtemp())
        self.web = self.dir / "web"
        self.adr = self.dir / "adr"
        self.web.mkdir()
        self.adr.mkdir()
        (self.adr / "0022-web.md").write_text("# x\n\n- **Статус:** accepted — owner\n\n| `react` | `vite` |\n", encoding="utf-8")
        (self.adr / "0099-other.md").write_text("# y\n\n- **Статус:** proposed\n\n`leftpad`\n", encoding="utf-8")
        (self.web / ".npmrc").write_text("ignore-scripts=true\n", encoding="utf-8")
        (self.web / "approved-dependencies.txt").write_text("# c\nreact ADR-0022\nvite ADR-0022\n", encoding="utf-8")
        self.pkg = {"dependencies": {"react": "19.3.1"}, "devDependencies": {"vite": "8.3.8"}}
        self.lock = {"lockfileVersion": 3, "packages": {
            "": {"dependencies": {"react": "19.3.1"}, "devDependencies": {"vite": "8.3.8"}},
            "node_modules/react": lock_entry("react", "19.3.1"),
            "node_modules/vite": lock_entry("vite", "8.3.8", dev=True),
            "node_modules/vite/node_modules/picomatch": lock_entry("picomatch", "4.0.3", dev=True),
        }}
        (self.web / "DEPENDENCIES.md").write_text("# deps\n\n<!-- deps:begin -->\n| a | b |\n|---|---|\n<!-- deps:end -->\n\ntail\n",
                                                  encoding="utf-8")
        self.save()
        check_deps.check(self.web, self.adr, write=True, today="2026-12-04")

    def save(self):
        (self.web / "package.json").write_text(json.dumps(self.pkg), encoding="utf-8")
        (self.web / "package-lock.json").write_text(json.dumps(self.lock), encoding="utf-8")

    def check(self):
        check_deps.check(self.web, self.adr)

    def close(self):
        shutil.rmtree(self.dir)


class CheckDeps(unittest.TestCase):
    def setUp(self):
        self.f = Fixture()
        self.addCleanup(self.f.close)

    def refuses(self, fragment):
        with self.assertRaises(check_deps.Failure) as cm:
            self.f.check()
        self.assertIn(fragment, str(cm.exception))

    def test_a_consistent_tree_passes_and_the_table_is_written(self):
        self.f.check()
        text = (self.f.web / "DEPENDENCIES.md").read_text(encoding="utf-8")
        self.assertIn("| `picomatch` | 4.0.3 | MIT | транзитивная, сборка и тесты | 2026-12-04 |", text)
        self.assertIn("| `react` | 19.3.1 | MIT | прямая, ADR-0022 | 2026-12-04 |", text)
        self.assertTrue(text.endswith("tail\n"))

    # Scenario 1: a direct dependency that is not approved.
    def test_an_unapproved_direct_dependency_is_refused(self):
        self.f.pkg["dependencies"]["leftpad"] = "1.0.0"
        self.f.lock["packages"][""]["dependencies"]["leftpad"] = "1.0.0"
        self.f.lock["packages"]["node_modules/leftpad"] = lock_entry("leftpad", "1.0.0")
        self.f.save()
        self.refuses("leftpad is not in approved-dependencies.txt")

    def test_a_range_instead_of_an_exact_version_is_refused(self):
        self.f.pkg["dependencies"]["react"] = "^19.3.1"
        self.f.save()
        self.refuses("exact version")

    # Scenario 4: a new name without an accepted ADR that names it.
    def test_an_approved_name_needs_an_accepted_adr_that_names_it(self):
        path = self.f.web / "approved-dependencies.txt"
        base = path.read_text(encoding="utf-8")
        path.write_text(base + "leftpad ADR-0099\n", encoding="utf-8")
        self.refuses("ADR-0099 is not accepted")
        path.write_text(base + "leftpad ADR-0022\n", encoding="utf-8")
        self.refuses("ADR-0022 does not name this package")
        path.write_text(base + "leftpad ADR-0123\n", encoding="utf-8")
        self.refuses("ADR-0123 does not exist")
        path.write_text(base + "leftpad\n", encoding="utf-8")
        self.refuses("expected '<name> ADR-NNNN'")

    # Scenario 2: the lockfile does not match package.json.
    def test_a_lockfile_that_does_not_match_is_refused(self):
        self.f.lock["packages"][""]["dependencies"]["react"] = "19.3.0"
        self.f.save()
        self.refuses("does not match package.json")

    def test_a_direct_dependency_missing_from_the_lockfile_is_refused(self):
        del self.f.lock["packages"]["node_modules/react"]
        self.f.save()
        self.refuses("react@19.3.1 is not locked")

    # Scenario 2: a locked package without a registry row, or a stale row.
    def test_a_locked_package_without_a_row_is_refused(self):
        self.f.lock["packages"]["node_modules/vite/node_modules/tinyglobby"] = lock_entry("tinyglobby", "0.2.15", dev=True)
        self.f.save()
        self.refuses("no row for tinyglobby 0.2.15")

    def test_a_row_for_a_package_no_longer_locked_is_refused(self):
        del self.f.lock["packages"]["node_modules/vite/node_modules/picomatch"]
        self.f.save()
        self.refuses("picomatch 4.0.3 is not in the lockfile")

    def test_a_changed_licence_is_refused(self):
        self.f.lock["packages"]["node_modules/react"]["license"] = "GPL-3.0"
        self.f.save()
        self.refuses("licence of react")

    def test_only_registry_packages_with_integrity(self):
        self.f.lock["packages"]["node_modules/react"]["resolved"] = "https://example.com/react.tgz"
        self.f.save()
        self.refuses("not from https://registry.npmjs.org/")
        self.f.lock["packages"]["node_modules/react"]["resolved"] = REG + "react/-/react-19.3.1.tgz"
        self.f.lock["packages"]["node_modules/react"]["integrity"] = ""
        self.f.save()
        self.refuses("integrity")

    # Scenario 3 (the static half): scripts stay off for any npm install.
    def test_install_scripts_must_be_off(self):
        (self.f.web / ".npmrc").write_text("save-exact=true\n", encoding="utf-8")
        self.refuses("ignore-scripts=true")

    def test_rewriting_keeps_the_date_of_unchanged_rows(self):
        check_deps.check(self.f.web, self.f.adr, write=True, today="2027-01-01")
        text = (self.f.web / "DEPENDENCIES.md").read_text(encoding="utf-8")
        self.assertIn("| `react` | 19.3.1 | MIT | прямая, ADR-0022 | 2026-12-04 |", text)


if __name__ == "__main__":
    unittest.main()
