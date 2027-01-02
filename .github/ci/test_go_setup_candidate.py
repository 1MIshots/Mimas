"""Inert contract, probe-provider and CLI fixtures; no Go binary is executed."""

import copy
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import go_setup_candidate as candidate

MODULE = 'module example.invalid/inert\n\ngo 1.27.0\n\ntoolchain go1.27.4\n'
ROOT = '/installed/go/1.27.4/x64'


def snapshot(root=ROOT):
    return {'version': 1, **candidate.contract(MODULE),
            'go_version': 'go version go1.27.4 linux/amd64',
            'env': {'GOVERSION': 'go1.27.4', 'GOROOT': root,
                    'GOTOOLCHAIN': 'local', 'GOENV': '', 'GOWORK': 'off'}}


class Contract(unittest.TestCase):
    def test_minimum_and_preferred_are_distinct_and_exact(self):
        c = candidate.contract(MODULE)
        self.assertEqual((c['minimum'], c['preferred']), ('1.27.0', '1.27.4'))
        self.assertEqual(len(c['module_sha256']), 64)

    def test_comments_supported_but_exact_module_digest_changes(self):
        c = candidate.contract('// inert\n' + MODULE.replace('go 1.27.0', 'go 1.27.0 // minimum'))
        self.assertEqual(c['preferred'], '1.27.4')
        self.assertNotEqual(c['module_sha256'], candidate.contract(MODULE)['module_sha256'])

    def test_missing_duplicate_or_malformed_directive_fails_closed(self):
        for source in (MODULE.replace('go 1.27.0\n', ''), MODULE.replace('toolchain go1.27.4\n', ''),
                       MODULE + 'go 1.27.0\n', MODULE + 'toolchain go1.27.4\n',
                       MODULE.replace('go 1.27.0', 'go 1.27.0 extra'),
                       MODULE.replace('toolchain go1.27.4', 'toolchain default'),
                       '/*\n' + MODULE + '*/', MODULE + 'x' * candidate.LIMIT):
            with self.subTest(source=source[:60]), self.assertRaises(ValueError):
                candidate.contract(source)

    def test_preview_development_short_and_noncanonical_versions_rejected(self):
        for value in ('1.27', '1.27rc1', '1.27.4-custom', 'devel', '1.027.4', '2.0.0', None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                candidate.version_number(value)

    def test_preferred_below_minimum_rejected(self):
        with self.assertRaises(ValueError):
            candidate.contract(MODULE.replace('toolchain go1.27.4', 'toolchain go1.26.9'))

    def test_snapshot_matches_explicit_direct_root_not_minimum_only(self):
        value = snapshot()
        self.assertEqual(candidate.validate_snapshot(MODULE, ROOT, value), value)
        value['env']['GOVERSION'] = 'go1.27.0'
        with self.assertRaises(ValueError):
            candidate.validate_snapshot(MODULE, ROOT, value)

    def test_wrong_version_or_version_command_inconsistency_rejected(self):
        for change in (('env', 'GOVERSION', 'go1.27.5'),
                       ('top', 'go_version', 'go version go1.27.0 linux/amd64'),
                       ('top', 'go_version', 'go version go1.27.4 windows/amd64'),
                       ('top', 'go_version', 'go version go1.27.4 linux/amd64\nextra')):
            value = snapshot()
            (value['env'] if change[0] == 'env' else value)[change[1]] = change[2]
            with self.subTest(change=change), self.assertRaises(ValueError):
                candidate.validate_snapshot(MODULE, ROOT, value)

    def test_wrong_root_or_auto_policy_rejected(self):
        for key, bad in (('GOROOT', '/different/direct/root'), ('GOTOOLCHAIN', 'auto'),
                         ('GOTOOLCHAIN', 'go1.27.4+auto'), ('GOENV', '/user/settings'),
                         ('GOWORK', '/user/go.work')):
            value = snapshot()
            value['env'][key] = bad
            with self.subTest(key=key), self.assertRaises(ValueError):
                candidate.validate_snapshot(MODULE, ROOT, value)

    def test_relative_noncanonical_and_downloaded_toolchain_root_rejected(self):
        for root in ('go', '/direct/../go', '/direct/./go', '/direct//go', '/direct/go/',
                     '//direct/go', '/direct/\nroot', '/pkg/mod/golang.org/toolchain@v0.0.1-go1.27.4.linux-amd64'):
            with self.subTest(root=root), self.assertRaises(ValueError):
                candidate.validate_snapshot(MODULE, root, snapshot(root))

    def test_unknown_or_missing_snapshot_environment_keys_rejected(self):
        cases = []
        value = snapshot(); value['secret'] = 'not-allowed'; cases.append(value)
        value = snapshot(); del value['env']['GOWORK']; cases.append(value)
        value = snapshot(); value['env']['TOKEN'] = 'not-allowed'; cases.append(value)
        value = snapshot(); value['version'] = True; cases.append(value)
        for value in cases:
            with self.subTest(keys=list(value)), self.assertRaises(ValueError):
                candidate.validate_snapshot(MODULE, ROOT, value)

    def test_forged_contract_or_module_change_rejected(self):
        value = snapshot(); value['preferred'] = '1.27.0'
        with self.assertRaises(ValueError):
            candidate.validate_snapshot(MODULE, ROOT, value)
        with self.assertRaises(ValueError):
            candidate.validate_snapshot(MODULE + '// new bytes\n', ROOT, snapshot())

    def test_identical_before_after_snapshots_pass_without_claiming_provenance(self):
        result = candidate.validate_pair(MODULE, ROOT, snapshot(), snapshot())
        self.assertTrue(result['consistent'])
        self.assertEqual(set(result), {'version', 'consistent', 'minimum', 'preferred', 'module_sha256'})

    def test_before_after_architecture_drift_rejected(self):
        changed = snapshot(); changed['go_version'] = 'go version go1.27.4 linux/arm64'
        with self.assertRaises(ValueError):
            candidate.validate_pair(MODULE, ROOT, snapshot(), changed)

    def test_duplicate_keys_and_nonfinite_json_rejected(self):
        for text in ('{"a":1,"a":2}', '{"env":{"a":1,"a":2}}', '{"n":NaN}', '{"n":Infinity}'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                candidate.strict_json(text)


class Probe(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='mimas-setup-fixture-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve() / 'go'
        (self.root / 'bin').mkdir(parents=True)
        (self.root / 'bin/go').write_text('# inert fixture, never executed\n')
        self.calls = []

    def runner(self, command, **kwargs):
        self.calls.append((command, kwargs))
        out = ('go version go1.27.4 linux/amd64\n' if command[1:] == ['version']
               else json.dumps(snapshot(str(self.root))['env']))
        return subprocess.CompletedProcess(command, 0, out.encode(), b'')

    def test_probe_calls_only_version_and_explicit_env_in_sterile_environment(self):
        with patch.dict('os.environ', {'DO_NOT_READ_SYNTHETIC_SECRET': 'must-not-copy', 'GOTOOLCHAIN': 'auto'}):
            got = candidate.probe(MODULE, str(self.root), self.runner)
        self.assertEqual(got, snapshot(str(self.root)))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[0][0], [str(self.root / 'bin/go'), 'version'])
        self.assertEqual(self.calls[1][0], [str(self.root / 'bin/go'), 'env', '-json', *sorted(candidate.ENV_KEYS)])
        for _, kwargs in self.calls:
            self.assertEqual(kwargs['env'], candidate.PROBE_ENV)
            self.assertNotIn('DO_NOT_READ_SYNTHETIC_SECRET', kwargs['env'])
            self.assertEqual(kwargs['timeout'], 10)
            self.assertTrue(kwargs['capture_output'])
            self.assertFalse(Path(kwargs['cwd']).exists())  # temporary probe dir cleaned

    def test_invalid_module_rejected_before_probe(self):
        with self.assertRaises(ValueError):
            candidate.probe('go 1.27.0\n', str(self.root), self.runner)
        self.assertEqual(self.calls, [])

    def test_root_symlink_is_not_accepted_as_canonical_pin(self):
        alias = self.root.parent / 'alias'; alias.symlink_to(self.root, target_is_directory=True)
        with self.assertRaises(ValueError):
            candidate.probe(MODULE, str(alias), self.runner)
        self.assertEqual(self.calls, [])

    def test_binary_symlink_or_missing_binary_rejected(self):
        (self.root / 'bin/go').unlink()
        with self.assertRaises(ValueError):
            candidate.probe(MODULE, str(self.root), self.runner)
        other = self.root.parent / 'other'; other.write_text('inert')
        (self.root / 'bin/go').symlink_to(other)
        with self.assertRaises(ValueError):
            candidate.probe(MODULE, str(self.root), self.runner)
        self.assertEqual(self.calls, [])

    def test_nonzero_stderr_and_oversize_output_rejected(self):
        for result in (subprocess.CompletedProcess([], 1, b'', b'synthetic'),
                       subprocess.CompletedProcess([], 0, b'', b'synthetic'),
                       subprocess.CompletedProcess([], 0, b'x' * (candidate.LIMIT + 1), b'')):
            with self.subTest(rc=result.returncode), self.assertRaises(ValueError):
                candidate.probe(MODULE, str(self.root), lambda *_args, **_kw: result)

    def test_timeout_propagates_for_safe_cli_handling(self):
        def timeout(*_args, **_kwargs):
            raise subprocess.TimeoutExpired(['inert'], 10)
        with self.assertRaises(subprocess.TimeoutExpired):
            candidate.probe(MODULE, str(self.root), timeout)


class CLI(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='mimas-setup-cli-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.module = self.root / 'go.mod'; self.module.write_text(MODULE)
        self.before = self.root / 'before.json'; self.before.write_text(json.dumps(snapshot()))
        self.after = self.root / 'after.json'; self.after.write_text(json.dumps(snapshot()))

    def invoke(self, command, extra=()):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = candidate.main([command, '--module', str(self.module), '--go-root', ROOT, *extra])
        return code, out.getvalue(), err.getvalue()

    def test_compare_entry_point_accepts_consistent_fixture(self):
        code, out, err = self.invoke('compare', ['--before', str(self.before), '--after', str(self.after)])
        self.assertEqual((code, err), (0, ''))
        self.assertTrue(json.loads(out)['consistent'])

    def test_snapshot_entry_point_uses_only_probe_result(self):
        with patch.object(candidate, 'probe', return_value=snapshot()) as probe:
            code, out, err = self.invoke('snapshot')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(json.loads(out), snapshot())
        probe.assert_called_once_with(MODULE, ROOT)

    def test_missing_pair_or_extra_snapshot_evidence_rejected(self):
        for command, args in (('compare', []), ('snapshot', ['--before', str(self.before)])):
            with self.subTest(command=command):
                code, out, err = self.invoke(command, args)
                self.assertEqual((code, out), (2, ''))
                self.assertIn('invalid input', err)

    def test_changed_snapshot_fails_without_exposing_raw_paths_or_errors(self):
        changed = snapshot(); changed['env']['GOROOT'] = '/private/inert-path'
        self.after.write_text(json.dumps(changed))
        code, out, err = self.invoke('compare', ['--before', str(self.before), '--after', str(self.after)])
        self.assertEqual((code, out), (2, ''))
        self.assertNotIn('/private', err)
        self.assertNotIn(str(self.root), err)

    def test_failed_probe_is_sanitized(self):
        with patch.object(candidate, 'probe', side_effect=OSError('synthetic private text')):
            code, out, err = self.invoke('snapshot')
        self.assertEqual((code, out), (2, ''))
        self.assertNotIn('private text', err)

    def test_input_size_bound_rejects_before_probe(self):
        self.module.write_text('x' * (candidate.LIMIT + 1))
        with patch.object(candidate, 'probe') as probe:
            code, out, err = self.invoke('snapshot')
        self.assertEqual((code, out), (2, ''))
        probe.assert_not_called()


if __name__ == '__main__':
    unittest.main()
