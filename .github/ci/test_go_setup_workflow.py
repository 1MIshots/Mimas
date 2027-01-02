"""Exercise the installed Panel gate with inert executables, not Go or Actions."""

from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
PIN = '924ae3a1cded613372ab5595356fb5720e22ba16'
SOURCE = (ROOT / '.github/workflows/ci.yml').read_text(encoding='utf-8')


def gate():
    start = SOURCE.index('      - name: Verify direct preferred Go toolchain\n')
    start = SOURCE.index('        run: |\n', start) + len('        run: |\n')
    lines = []
    for line in SOURCE[start:].splitlines():
        if line.startswith('      - '):
            break
        if not line.startswith('          '):
            raise AssertionError('unexpected gate indentation')
        lines.append(line[10:])
    return '\n'.join(lines) + '\n'


class Wiring(unittest.TestCase):
    def test_only_panel_setup_is_pinned_and_cache_disabled(self):
        panel = SOURCE.split('  panel:\n', 1)[1].split('      - name: PostgreSQL 18', 1)[0]
        self.assertIn('actions/setup-go@' + PIN + ' # v6.5.0', panel)
        self.assertIn('id: panel_go', panel)
        self.assertIn("GOTOOLCHAIN: ''", panel)
        self.assertIn('go-version-file: go.mod', panel)
        self.assertIn('cache: false', panel)
        self.assertNotIn('\n          go-version:', panel)
        self.assertEqual(SOURCE.count('actions/setup-go@' + PIN), 1)

    def test_gate_runs_immediately_after_setup_before_postgres(self):
        self.assertLess(SOURCE.index('id: panel_go'), SOURCE.index('name: Verify direct preferred'))
        self.assertLess(SOURCE.index('name: Verify direct preferred'), SOURCE.index('name: PostgreSQL 18'))
        self.assertIn('MIMAS_SETUP_GO_VERSION: ${{ steps.panel_go.outputs.go-version }}', SOURCE)

    def test_single_version_source_and_project_cap_unchanged(self):
        self.assertNotIn('1.27.', gate())
        self.assertIn('go 1.27.0\n', (ROOT / 'go.mod').read_text())
        self.assertIn('toolchain go1.27.4\n', (ROOT / 'go.mod').read_text())
        self.assertIn('    timeout-minutes: 30\n', SOURCE.split('  panel:\n', 1)[1].split('    services:', 1)[0])


class Gate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='mimas-setup-gate-')
        self.addCleanup(self.tmp.cleanup)
        self.directory = Path(self.tmp.name)
        self.cache = self.directory / 'toolcache'
        self.go_root = self.cache / 'go/1.27.4/x64'
        self.bin = self.go_root / 'bin'
        self.bin.mkdir(parents=True)
        self.helper = self.directory / 'helpers'
        self.helper.mkdir()
        self.marker = self.directory / 'probe-arguments'
        self.go = self.bin / 'go'
        self.go.write_text('''#!/bin/bash
case "$*" in
  "env GOROOT") printf '%s\\n' "$FIXTURE_GO_ROOT" ;;
  "env GOVERSION") printf '%s\\n' "$FIXTURE_GO_VERSION" ;;
  *) exit 88 ;;
esac
exit "${FIXTURE_GO_STATUS:-0}"
''')
        self.go.chmod(0o755)
        python = self.helper / 'python3'
        python.write_text('''#!/bin/bash
printf '%s\\n' "$@" > "$FIXTURE_PROBE_MARKER"
exit "${FIXTURE_PROBE_STATUS:-0}"
''')
        python.chmod(0o755)
        self.env = {'PATH': str(self.bin) + ':' + str(self.helper) + ':/usr/bin:/bin',
                    'GOTOOLCHAIN': 'local', 'MIMAS_SETUP_GO_VERSION': '1.27.4',
                    'RUNNER_TOOL_CACHE': str(self.cache), 'FIXTURE_GO_ROOT': str(self.go_root),
                    'FIXTURE_GO_VERSION': 'go1.27.4', 'FIXTURE_PROBE_MARKER': str(self.marker)}

    def run_gate(self, **changes):
        return subprocess.run(['/bin/bash', '-c', gate()], env=dict(self.env, **changes),
                              cwd=ROOT, capture_output=True, text=True, timeout=10)

    def test_real_gate_invokes_snapshot_on_output_bound_direct_root(self):
        result = self.run_gate()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.marker.read_text().splitlines(), [
            '.github/ci/go_setup_candidate.py', 'snapshot', '--module', 'go.mod',
            '--go-root', str(self.go_root)])

    def test_missing_or_auto_switch_policy_stops_before_go_and_probe(self):
        for value in ('', 'auto', 'go1.27.4+auto'):
            with self.subTest(value=value):
                self.assertNotEqual(self.run_gate(GOTOOLCHAIN=value).returncode, 0)
                self.assertFalse(self.marker.exists())

    def test_missing_action_output_stops(self):
        self.assertNotEqual(self.run_gate(MIMAS_SETUP_GO_VERSION='').returncode, 0)
        self.assertFalse(self.marker.exists())

    def test_missing_toolcache_stops(self):
        self.assertNotEqual(self.run_gate(RUNNER_TOOL_CACHE='').returncode, 0)
        self.assertFalse(self.marker.exists())

    def test_wrong_path_tool_stops_before_probe(self):
        self.assertNotEqual(self.run_gate(PATH=str(self.helper) + ':' + str(self.bin) + ':/usr/bin:/bin',
                                         MIMAS_SETUP_GO_VERSION='1.27.0').returncode, 0)
        self.assertFalse(self.marker.exists())

    def test_effective_root_or_version_disagreement_stops(self):
        for change in ({'FIXTURE_GO_ROOT': '/other/root'}, {'FIXTURE_GO_VERSION': 'go1.27.0'}):
            with self.subTest(change=change):
                self.assertNotEqual(self.run_gate(**change).returncode, 0)
                self.assertFalse(self.marker.exists())

    def test_go_env_failure_is_not_accepted(self):
        self.assertNotEqual(self.run_gate(FIXTURE_GO_STATUS='17').returncode, 0)
        self.assertFalse(self.marker.exists())

    def test_snapshot_failure_is_propagated(self):
        self.assertEqual(self.run_gate(FIXTURE_PROBE_STATUS='2').returncode, 2)
        self.assertTrue(self.marker.exists())


if __name__ == '__main__':
    unittest.main()
