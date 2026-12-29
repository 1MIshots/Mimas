"""Independent inert Bash-entry-point checks; no action, network or Go build."""

import json
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
PREFERRED = "1.27.4"
PIN = "924ae3a1cded613372ab5595356fb5720e22ba16"
MODULE = "module example.invalid/inert\n\ngo 1.27.0\n\ntoolchain go1.27.4\n"


def panel_source():
    return (ROOT / ".github/workflows/ci.yml").read_text().split("\n  panel:\n", 1)[1].split("\n  xray-selective:\n", 1)[0]


def gate_source():
    after = panel_source().split("      - name: Verify direct preferred Go toolchain\n", 1)[1]
    lines = after.split("        run: |\n", 1)[1].splitlines()
    result = []
    for line in lines:
        if line and not line.startswith("          "):
            break
        result.append(line[10:])
    return "\n".join(result) + "\n"


def fake_go(path, root, version, env_failure=None):
    """Only version/env answers; every unsupported command exits unsuccessfully."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/usr/bin/python3\nimport json,sys\n"
                    + "root=" + repr(str(root)) + "\nversion=" + repr(version) + "\n"
                    + "values={'GOVERSION':'go'+version,'GOROOT':root,'GOTOOLCHAIN':'local','GOENV':'','GOWORK':'off'}\n"
                    + "args=sys.argv[1:]\n"
                    + "if args == ['env', " + repr(env_failure) + "]: print(values[args[1]]); sys.exit(7)\n"
                    + "if args == ['version']: print('go version go'+version+' linux/amd64')\n"
                    + "elif args[:2] == ['env','-json']: print(json.dumps({key:values[key] for key in args[2:]}))\n"
                    + "elif len(args)==2 and args[0]=='env' and args[1] in values: print(values[args[1]])\n"
                    + "else: sys.exit(99)\n")
    path.chmod(0o700)


class IndependentGoSetupWorkflow(unittest.TestCase):
    def run_gate(self, *, version=PREFERRED, action_version=PREFERRED, local="local",
                 alternative=False, symlink=False, module=MODULE, env_failure=None):
        with tempfile.TemporaryDirectory(prefix="mimas-independent-setup-") as temporary:
            work = Path(temporary)
            (work / ".github/ci").mkdir(parents=True)
            (work / ".github/ci/go_setup_candidate.py").write_bytes(
                (ROOT / ".github/ci/go_setup_candidate.py").read_bytes())
            (work / "go.mod").write_text(module)
            cache = work / "toolcache"
            root = cache / "go" / action_version / "x64"
            real_root = work / "noncanonical-installation" if symlink else root
            fake_go(real_root / "bin/go", root, version, env_failure)
            if symlink:
                root.parent.mkdir(parents=True, exist_ok=True)
                root.symlink_to(real_root, target_is_directory=True)
            executable_dir = root / "bin"
            if alternative:
                executable_dir = work / "other/bin"
                fake_go(executable_dir / "go", root, version)
            # Intentionally do not copy the host environment, tokens or caches.
            env = {"PATH": str(executable_dir) + ":/usr/bin:/bin",
                   "RUNNER_TOOL_CACHE": str(cache), "GOTOOLCHAIN": local,
                   "MIMAS_SETUP_GO_VERSION": action_version}
            return subprocess.run(["bash", "-c", gate_source()], cwd=work,
                                  env=env, capture_output=True, timeout=10)

    def test_exact_pinned_setup_only_in_panel_and_no_second_version_literal(self):
        panel = panel_source()
        self.assertIn("uses: actions/setup-go@" + PIN, panel)
        self.assertNotIn("go-version:", panel)
        self.assertNotIn(PREFERRED, panel)
        self.assertIn("go-version-file: go.mod", panel)
        self.assertIn("GOTOOLCHAIN: ''", panel)
        self.assertIn("cache: false", panel)
        self.assertIn("runs-on: ubuntu-24.04", panel)
        self.assertIn("timeout-minutes: 30", panel)
        self.assertIn("if: needs.changes.outputs.panel == 'true'", panel)
        self.assertEqual(panel.count("uses: actions/setup-go@"), 1)

    def test_entry_point_accepts_direct_preferred_binary(self):
        result = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stderr)
        snapshot = json.loads(result.stdout)
        self.assertEqual(snapshot["preferred"], PREFERRED)
        self.assertEqual(snapshot["minimum"], "1.27.0")

    def test_wrong_effective_switch_policy_is_not_hidden_by_sterile_probe(self):
        for local in ("", "auto", "go1.27.4+auto"):
            with self.subTest(local=local):
                self.assertNotEqual(self.run_gate(local=local).returncode, 0)

    def test_empty_action_output_cannot_fall_back_to_path_tool(self):
        self.assertNotEqual(self.run_gate(action_version="").returncode, 0)

    def test_alternative_path_go_is_not_replaced_by_explicit_probe(self):
        self.assertNotEqual(self.run_gate(alternative=True).returncode, 0)

    def test_go_env_failure_is_not_swallowed_by_valid_looking_stdout(self):
        for name in ("GOROOT", "GOVERSION"):
            with self.subTest(name=name):
                self.assertEqual(self.run_gate(env_failure=name).returncode, 7)

    def test_minimum_toolchain_cannot_pass_as_preferred(self):
        result = self.run_gate(version="1.27.0", action_version="1.27.0")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Go setup candidate: invalid input", result.stderr)

    def test_version_command_environment_cannot_disagree_with_action_output(self):
        self.assertNotEqual(self.run_gate(version="1.27.0").returncode, 0)

    def test_symlink_installation_does_not_pass_direct_root_requirement(self):
        self.assertNotEqual(self.run_gate(symlink=True).returncode, 0)

    def test_current_module_preference_rechecked_not_literal_from_prior_report(self):
        self.assertNotEqual(self.run_gate(module=MODULE.replace("toolchain go1.27.4", "toolchain go1.27.5")).returncode, 0)

    def test_gate_precedes_original_pg_and_tests_without_disabling_them(self):
        panel = panel_source()
        self.assertLess(panel.index("Verify direct preferred Go toolchain"), panel.index("PostgreSQL 18 client and server binaries"))
        self.assertNotIn("continue-on-error", panel)
        self.assertIn("go test -race -count=1 -v $(go list ./panel/... | grep -v '/panel/e2e$')", panel)
        self.assertIn("go test -race -count=1 -json ./panel/e2e | python3 .github/ci/check_a2_e2e.py", panel)
        self.assertIn("MIMAS_TEST_DATABASE_REQUIRED: '1'", panel)
        self.assertIn("MUTATIONS: ${{ needs.changes.outputs.mutations }}", panel)


if __name__ == "__main__":
    unittest.main()
