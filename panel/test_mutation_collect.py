"""Inert temporary Git repositories and injected API fixtures, never real cases."""

import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import mutation_collect as collect
import mutation_metadata as metadata

MODULE = Path(collect.__file__).resolve()
SOURCE = "CASES = [('fixture-a', 'inert', 'unused'), ('fixture-b', 'inert', 'unused')]\nraise RuntimeError('source must not execute')\n"


def git(root, *args):
    return subprocess.run(['git', *args], cwd=root, check=True, capture_output=True,
                          text=True).stdout.strip()


class Transport:
    def __init__(self, value):
        self.value = copy.deepcopy(value)
        self.calls, self.downloads = [], []

    def request_json(self, path):
        self.calls.append(path)
        return self.value['responses'][path]

    def download_receipt(self, ident):
        self.downloads.append(ident)
        return self.value['receipts'][str(ident)]


def fixture(plan, api_head):
    identity = plan['identity']
    root = 'https://api.github.com/repos/fixture/repo/actions'
    jobs, artifacts, downloads = [], [], {}
    for number, (group, assigned) in enumerate(plan['groups'].items(), 1):
        jobs.append({'id': number, 'run_id': identity['run_id'], 'run_attempt': identity['run_attempt'],
                     'head_sha': api_head, 'run_url': root + '/runs/501',
                     'url': root + '/jobs/' + str(number), 'name': metadata.job_name(group),
                     'status': 'completed', 'conclusion': 'success'})
        artifact_id = number + 10
        artifacts.append({'id': artifact_id, 'name': metadata.artifact_name(identity, group),
                          'expired': False, 'workflow_run': {'id': 501, 'head_sha': api_head}})
        downloads[str(artifact_id)] = {'version': 1, 'plan_sha256': plan['plan_sha256'],
                                       'identity': copy.deepcopy(identity), 'group': group,
                                       'job_id': number, 'log': '\n'.join([
                                           *('CAUGHT ' + name for name in assigned),
                                           f'{len(assigned)}/{len(assigned)} panel mutations caught'])}
    responses = {metadata.endpoint(identity, 'jobs', 1): {'total_count': len(jobs), 'jobs': jobs},
                 metadata.endpoint(identity, 'artifacts', 1): {'total_count': len(artifacts), 'artifacts': artifacts}}
    return {'responses': responses, 'receipts': downloads}


class Collector(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='mimas-collect-fixture-')
        self.addCleanup(self.temp.cleanup)
        self.outer = Path(self.temp.name)
        self.root = self.outer / 'repo'
        self.root.mkdir()
        git(self.root, 'init', '-q')
        git(self.root, 'config', 'user.name', 'Fixture')
        git(self.root, 'config', 'user.email', 'fixture@example.invalid')
        (self.root / 'panel').mkdir()
        (self.root / collect.SOURCE).write_text(SOURCE, encoding='utf-8')
        git(self.root, 'add', '.')
        git(self.root, 'commit', '-qm', 'inert base')
        self.base = git(self.root, 'rev-parse', 'HEAD')
        (self.root / 'note.txt').write_text('head\n')
        git(self.root, 'add', '.')
        git(self.root, 'commit', '-qm', 'inert head')
        self.head = git(self.root, 'rev-parse', 'HEAD')
        self.identity = {'repository': 'fixture/repo', 'event': 'pull_request', 'base_sha': self.base,
                         'head_sha': self.head, 'tested_sha': self.head,
                         'tested_tree_sha': git(self.root, 'rev-parse', 'HEAD^{tree}'),
                         'run_id': 501, 'run_attempt': 2}
        self.context = {'event': 'pull_request', 'identity': self.identity,
                        'api_head_sha': 'a' * 40, 'checkout_mode': 'head'}
        self.planner = {'full': 'false', 'panel': 'true', 'mutations': 'all', 'ui': 'false'}

    def planned(self, selector=None, groups=2):
        return collect.prepare(self.root, self.context, self.planner, selector, groups)

    def prepared_transport(self, selector=None, groups=2):
        plan = self.planned(selector, groups)['plan']
        return Transport(fixture(plan, self.context['api_head_sha']))

    def run_collect(self, transport=None, selector=None, groups=2):
        if transport is None:
            transport = self.prepared_transport(selector, groups)
        return collect.collect(self.root, self.context, self.planner, transport, selector, groups)

    def test_committed_source_is_read_as_data_and_inputs_detached(self):
        before = copy.deepcopy((self.context, self.planner))
        result = self.run_collect()
        self.assertTrue(result['audit']['complete'])
        self.assertEqual(result['plan']['manifest']['cases'], ['fixture-a', 'fixture-b'])
        self.assertEqual((self.context, self.planner), before)
        result['plan']['identity']['run_id'] = 999
        self.assertEqual(self.identity['run_id'], 501)

    def test_both_all_mode_global_full_combinations_keep_every_case(self):
        for full in ('true', 'false'):
            self.planner['full'] = full
            with self.subTest(full=full):
                result = self.run_collect(selector=lambda _: self.fail('all must not select'))
                self.assertEqual(result['audit']['expected'], 2)

    def test_changed_selection_is_bound_to_verified_snapshot(self):
        self.planner['mutations'] = 'changed'
        observed = []
        def selector(snapshot):
            observed.append(snapshot)
            self.assertEqual(snapshot.base_sha, self.base)
            self.assertEqual(snapshot.tested_sha, self.head)
            self.assertEqual(snapshot.source, SOURCE)
            return ['fixture-b']
        result = self.run_collect(selector=selector)
        self.assertEqual(result['plan']['manifest']['cases'], ['fixture-b'])
        self.assertTrue(result['audit']['complete'])
        self.assertTrue(observed)

    def test_changed_empty_and_conservative_fallback(self):
        self.planner['mutations'] = 'changed'
        for selected, expected in (([], 0), (None, 2)):
            with self.subTest(selected=selected):
                result = self.run_collect(selector=lambda _: selected)
                self.assertEqual(result['audit']['expected'], expected)
                self.assertTrue(result['audit']['complete'])

    def test_changed_requires_explicit_trusted_selector(self):
        self.planner['mutations'] = 'changed'
        with self.assertRaises(ValueError):
            self.planned()
        for selected in (['fixture-a', 'fixture-a'], ['not-in-source'], True, 'fixture-a'):
            with self.subTest(selected=selected), self.assertRaises(ValueError):
                self.planned(lambda _: selected)

    def test_dirty_tracked_and_untracked_checkouts_refused(self):
        path = self.root / 'note.txt'
        path.write_text('dirty')
        with self.assertRaises(ValueError):
            self.planned()
        git(self.root, 'checkout', '--', 'note.txt')
        (self.root / 'untracked').write_text('dirty')
        with self.assertRaises(ValueError):
            self.planned()

    def test_hidden_index_entries_refused(self):
        for flag, undo in (('--assume-unchanged', '--no-assume-unchanged'),
                           ('--skip-worktree', '--no-skip-worktree')):
            with self.subTest(flag=flag):
                git(self.root, 'update-index', flag, 'note.txt')
                with self.assertRaises(ValueError):
                    self.planned()
                git(self.root, 'update-index', undo, 'note.txt')

    def test_wrong_head_tree_and_commit_object_refused(self):
        for field, value in (('tested_sha', self.base), ('tested_tree_sha', '9' * 40),
                              ('head_sha', self.base), ('base_sha', self.identity['tested_tree_sha'])):
            with self.subTest(field=field):
                old = self.identity[field]
                self.identity[field] = value
                with self.assertRaises(ValueError):
                    self.planned()
                self.identity[field] = old

    def test_subdirectory_root_and_missing_root_refused(self):
        for root in (self.root / 'panel', self.outer / 'absent'):
            with self.subTest(root=root), self.assertRaises((ValueError, OSError)):
                collect.prepare(root, self.context, self.planner)

    def test_merge_mode_requires_exact_two_ordered_parents(self):
        tree = self.identity['tested_tree_sha']
        merge = git(self.root, 'commit-tree', tree, '-p', self.base, '-p', self.head, '-m', 'inert merge')
        git(self.root, 'checkout', '--detach', merge)
        self.identity['tested_sha'] = merge
        self.context['checkout_mode'] = 'merge'
        self.assertTrue(self.run_collect()['audit']['complete'])
        for parents in ((self.head, self.base), (self.head,), (self.base,)):
            args = ['commit-tree', tree]
            for parent in parents:
                args += ['-p', parent]
            wrong = git(self.root, *args, '-m', 'wrong parents')
            git(self.root, 'checkout', '--detach', wrong)
            self.identity['tested_sha'] = wrong
            with self.subTest(parents=parents), self.assertRaises(ValueError):
                self.planned()

    def test_git_replacement_objects_do_not_relabel_graph(self):
        git(self.root, 'replace', self.head, self.base)
        self.assertTrue(self.run_collect()['audit']['complete'])

    def test_source_symlink_blob_refused(self):
        path = self.root / collect.SOURCE
        path.unlink()
        path.symlink_to('../note.txt')
        git(self.root, 'add', '.')
        git(self.root, 'commit', '-qm', 'symlink not source')
        head = git(self.root, 'rev-parse', 'HEAD')
        self.identity.update(head_sha=head, tested_sha=head, tested_tree_sha=git(self.root, 'rev-parse', 'HEAD^{tree}'))
        with self.assertRaises(ValueError):
            self.planned()

    def test_context_and_bounds_fail_before_transport(self):
        for field, value in (('api_head_sha', 'invalid'), ('checkout_mode', 'invented')):
            old = self.context[field]
            self.context[field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.run_collect(transport=object())
            self.context[field] = old
        self.context['plan'] = {'artifact-claim': 'cannot choose trust'}
        with self.assertRaises(ValueError):
            self.planned()
        del self.context['plan']
        for bound in (0, 129, True):
            with self.subTest(bound=bound), self.assertRaises(ValueError):
                self.planned(groups=bound)

    def test_skipped_and_nonpr_legacy_paths_do_not_touch_checkout_or_transport(self):
        for event in ('push', 'workflow_dispatch', 'unknown-conservative-event'):
            planner = dict(self.planner, full='true')
            result = collect.collect('/absent', {'event': event}, planner, object())
            self.assertEqual(result['path'], 'legacy-all')
            self.assertIsNone(result['audit'])
            self.assertIsNone(result['plan'])
        planner = dict(self.planner, panel='false', mutations='changed')
        result = collect.collect('/absent', {'event': 'pull_request'}, planner, object())
        self.assertEqual(result['path'], 'planned-skip')
        self.assertIsNone(result['audit'])
        with self.assertRaises(ValueError):
            collect.collect('/absent', {'event': 'push'}, self.planner, object())

    def test_missing_duplicate_or_unsuccessful_group_prevents_download(self):
        for change in ('missing', 'duplicate', 'cancelled', 'wrong-run', 'old-attempt'):
            transport = self.prepared_transport()
            body = next(v for v in transport.value['responses'].values() if 'jobs' in v)
            jobs = body['jobs']
            if change == 'missing':
                jobs.pop(); body['total_count'] -= 1
            elif change == 'duplicate':
                jobs[1]['name'] = jobs[0]['name']
            elif change == 'cancelled':
                jobs[0]['conclusion'] = 'cancelled'
            elif change == 'wrong-run':
                jobs[0]['run_id'] += 1
            else:
                jobs[0]['run_attempt'] -= 1
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.run_collect(transport)
            self.assertFalse(transport.downloads)

    def test_invalid_current_artifact_prevents_download(self):
        for change in ('missing', 'duplicate', 'expired', 'wrong-run', 'unknown'):
            transport = self.prepared_transport()
            body = next(v for v in transport.value['responses'].values() if 'artifacts' in v)
            artifacts = body['artifacts']
            if change == 'missing':
                artifacts.pop(); body['total_count'] -= 1
            elif change == 'duplicate':
                artifacts[1]['name'] = artifacts[0]['name']
            elif change == 'expired':
                artifacts[0]['expired'] = True
            elif change == 'wrong-run':
                artifacts[0]['workflow_run']['id'] += 1
            else:
                artifacts[0]['name'] = artifacts[0]['name'].replace('group-001', 'foreign')
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.run_collect(transport)
            self.assertFalse(transport.downloads)

    def test_old_artifact_is_visible_but_never_downloaded(self):
        transport = self.prepared_transport()
        body = next(v for v in transport.value['responses'].values() if 'artifacts' in v)
        old = copy.deepcopy(body['artifacts'][0])
        old.update(id=999, name=old['name'].replace('-501-2-', '-501-1-'))
        body['artifacts'].append(old); body['total_count'] += 1
        self.assertTrue(self.run_collect(transport)['audit']['complete'])
        self.assertEqual(transport.downloads, [11, 12])

    def test_download_content_cannot_override_plan_or_group(self):
        transport = self.prepared_transport()
        transport.value['receipts']['11']['identity']['run_attempt'] = 1
        self.assertFalse(self.run_collect(transport)['audit']['complete'])
        transport = self.prepared_transport()
        transport.value['receipts']['12'] = transport.value['receipts']['11']
        with self.assertRaises(ValueError):
            self.run_collect(transport)

    def test_complete_pagination_and_stable_total_bound(self):
        transport = self.prepared_transport()
        for kind in ('jobs', 'artifacts'):
            key = metadata.endpoint(self.identity, kind, 1)
            rows = transport.value['responses'][key][kind]
            for i in range(1000, 1100):
                extra = copy.deepcopy(rows[0]); extra.update(id=i, name='unrelated-' + str(i))
                if kind == 'jobs':
                    extra.update(url='https://api.github.com/repos/fixture/repo/actions/jobs/' + str(i),
                                 conclusion='skipped')
                rows.append(extra)
            transport.value['responses'][key] = {'total_count': len(rows), kind: rows[:100]}
            transport.value['responses'][metadata.endpoint(self.identity, kind, 2)] = {
                'total_count': len(rows), kind: rows[100:]}
        self.assertTrue(self.run_collect(transport)['audit']['complete'])
        self.assertEqual(len(transport.calls), 4)
        path = metadata.endpoint(self.identity, 'jobs', 2)
        transport.value['responses'][path]['total_count'] = 101
        with self.assertRaises(ValueError):
            self.run_collect(transport)

    def test_invalid_page_total_and_duplicate_id_refused(self):
        for total in (True, -1, 10001, '2'):
            transport = self.prepared_transport()
            next(v for v in transport.value['responses'].values() if 'jobs' in v)['total_count'] = total
            with self.subTest(total=total), self.assertRaises(ValueError):
                self.run_collect(transport)
        transport = self.prepared_transport()
        body = next(v for v in transport.value['responses'].values() if 'jobs' in v)
        body['jobs'][1]['id'] = body['jobs'][0]['id']
        with self.assertRaises(ValueError):
            self.run_collect(transport)

    def test_checkout_change_during_selector_and_download_refused(self):
        self.planner['mutations'] = 'changed'
        def changed_selector(_):
            (self.root / 'note.txt').write_text('changed')
            return ['fixture-a']
        with self.assertRaises(ValueError):
            self.planned(changed_selector)
        git(self.root, 'checkout', '--', 'note.txt')
        self.planner['mutations'] = 'all'
        transport = self.prepared_transport()
        original = transport.download_receipt
        def download(ident):
            (self.root / 'note.txt').write_text('changed')
            return original(ident)
        transport.download_receipt = download
        with self.assertRaises(ValueError):
            self.run_collect(transport)

    def test_cli_plan_and_audit_use_inert_fixture_no_live_transport(self):
        context = self.outer / 'context.json'; context.write_text(json.dumps(self.context))
        planner = self.outer / 'planner.json'; planner.write_text(json.dumps(self.planner))
        plan = self.planned()['plan']
        transcript = self.outer / 'transcript.json'; transcript.write_text(json.dumps(fixture(plan, self.context['api_head_sha'])))
        args = [sys.executable, str(MODULE), '--checkout', str(self.root), '--context', str(context),
                '--planner', str(planner), '--max-groups', '2']
        for command, extra in (('plan', []), ('audit', ['--transcript', str(transcript)])):
            r = subprocess.run(args[:2] + [command] + args[2:] + extra, capture_output=True, text=True, timeout=20)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout)['plan'], plan)
        r = subprocess.run(args[:2] + ['audit'] + args[2:], capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 2)
        self.assertNotIn(str(self.root), r.stderr)
        self.assertNotIn('Traceback', r.stderr)


if __name__ == '__main__':
    unittest.main()
