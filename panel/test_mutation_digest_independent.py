"""Independent inert raw-ZIP/listing binding scenarios, without network or runners.

The tiny committed case manifest is read as data only. Digest agreement proves
byte consistency with the selected listing, not upload provenance or job success.
"""

import copy
import hashlib
import io
import json
from pathlib import Path
import socket
import stat
import subprocess
import tempfile
import unittest
from unittest import mock
import zipfile

import mutation_collect as collector
import mutation_metadata as metadata
import mutation_partition as partition
import mutation_transport as transport

SOURCE = "CASES = [('inert copper',), ('inert silver',)]\nraise AssertionError('data only')\n"
API_HEAD = 'd' * 40


def encoded(value):
    return json.dumps(value, separators=(',', ':'), allow_nan=False).encode('utf-8')


def digest(raw):
    return 'sha256:' + hashlib.sha256(raw).hexdigest()


def zipped(value, *, year=2025, method=zipfile.ZIP_STORED):
    out = io.BytesIO()
    entry = zipfile.ZipInfo('receipt.json', date_time=(year, 1, 2, 3, 4, 6))
    entry.create_system = 3
    entry.external_attr = (stat.S_IFREG | 0o600) << 16
    entry.compress_type = method
    with zipfile.ZipFile(out, 'w') as archive:
        archive.writestr(entry, encoded(value))
    return out.getvalue()


class ByteStream(io.BytesIO):
    def close(self):
        self.final_position = self.tell()
        super().close()


class Listings:
    def __init__(self, plan):
        self.identity = copy.deepcopy(plan['identity'])
        self.paths, self.streams = [], []
        self.artifacts, self.jobs, self.receipts, self.raw = [], [], {}, {}
        self.hook = None
        identity = self.identity
        self.run = f"/repos/{identity['repository']}/actions/runs/{identity['run_id']}"
        self.api = f"https://api.github.com/repos/{identity['repository']}/actions"
        self.snapshot = dict(id=identity['run_id'], run_attempt=identity['run_attempt'],
                             head_sha=API_HEAD, event='pull_request',
                             repository={'full_name': identity['repository']},
                             url='https://api.github.com' + self.run)
        for number, (group, names) in enumerate(plan['groups'].items(), 1):
            jobid, artifactid = 8100 + number, 9100 + number
            self.jobs.append(dict(id=jobid, run_id=identity['run_id'], head_sha=API_HEAD,
                                  run_url=self.api + f"/runs/{identity['run_id']}",
                                  url=self.api + f'/jobs/{jobid}', name=metadata.job_name(group),
                                  status='completed', conclusion='success'))
            receipt = dict(version=1, identity=copy.deepcopy(identity),
                           plan_sha256=plan['plan_sha256'], group=group, job_id=jobid,
                           log='\n'.join([*('CAUGHT ' + name for name in names),
                                          f'{len(names)}/{len(names)} panel mutations caught']))
            raw = zipped(receipt)
            self.receipts[artifactid], self.raw[artifactid] = receipt, raw
            self.artifacts.append(dict(id=artifactid, name=metadata.artifact_name(identity, group),
                                       expired=False, workflow_run={'id': identity['run_id'], 'head_sha': API_HEAD},
                                       digest=digest(raw), archive_download_url='https://ignored.invalid/not-read'))

    def zip_path(self, ident):
        return f"/repos/{self.identity['repository']}/actions/artifacts/{ident}/zip"

    def open_read(self, path):
        self.paths.append(path)
        if self.hook is not None:
            self.hook(path)
        if path == self.run:
            data = encoded(self.snapshot)
        elif path == metadata.endpoint(self.identity, 'jobs', 1):
            data = encoded({'total_count': len(self.jobs), 'jobs': self.jobs})
        elif path == metadata.endpoint(self.identity, 'artifacts', 1):
            data = encoded({'total_count': len(self.artifacts), 'artifacts': self.artifacts})
        else:
            ids = [ident for ident in self.raw if path == self.zip_path(ident)]
            if len(ids) != 1:
                raise AssertionError('unexpected inert path')
            data = self.raw[ids[0]]
        stream = ByteStream(data)
        self.streams.append(stream)
        return stream


class IndependentDigest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='mimas-digest-independent-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.git('init', '-q')
        self.git('config', 'user.name', 'inert fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        (self.root / 'panel').mkdir()
        (self.root / 'panel/mutation_check.py').write_text(SOURCE, encoding='utf-8')
        self.git('add', '.')
        self.git('commit', '-qm', 'inert base')
        base = self.git('rev-parse', 'HEAD')
        (self.root / 'head.txt').write_text('inert head\n', encoding='utf-8')
        self.git('add', '.')
        self.git('commit', '-qm', 'inert head')
        head = self.git('rev-parse', 'HEAD')
        self.identity = dict(repository='inert/digest-project', event='pull_request', run_id=622,
                             run_attempt=7, base_sha=base, head_sha=head, tested_sha=head,
                             tested_tree_sha=self.git('rev-parse', 'HEAD^{tree}'))
        self.context = dict(event='pull_request', identity=self.identity,
                            api_head_sha=API_HEAD, checkout_mode='head')
        self.planner = dict(full='false', panel='true', mutations='all', docs='true')
        manifest = partition.expected_manifest(SOURCE)
        self.plan = partition.build_plan(manifest, manifest, self.planner, self.identity, 2)
        self.provider = Listings(self.plan)

    def git(self, *args):
        return subprocess.run(['git', *args], cwd=self.root, capture_output=True,
                              text=True, timeout=10, check=True).stdout.strip()

    def collect(self):
        return transport.collect(self.root, self.context, self.planner, self.provider, max_groups=2)

    def filled(self):
        value = transport.BoundedTransport(self.context, self.plan, self.provider)
        value.begin()
        value.request_json(metadata.endpoint(self.identity, 'jobs', 1))
        value.request_json(metadata.endpoint(self.identity, 'artifacts', 1))
        return value

    def reject_before_decode(self, adapter=None, ident=9101):
        if adapter is None:
            adapter = self.filled()
        with mock.patch.object(transport, '_decode_receipt') as decode:
            with self.assertRaises(ValueError):
                adapter.download_receipt(ident)
            decode.assert_not_called()
        self.assertTrue(adapter.failed)
        with self.assertRaises(ValueError):
            adapter.finish()
        self.assertTrue(all(stream.closed for stream in self.provider.streams))

    def test_exact_listing_digests_complete_full_collector_entrypoint(self):
        with mock.patch.object(socket, 'create_connection', side_effect=AssertionError('no network')):
            result = self.collect()
        self.assertTrue(result['audit']['complete'])
        self.assertEqual(self.provider.paths, [self.provider.run,
                         metadata.endpoint(self.identity, 'jobs', 1),
                         metadata.endpoint(self.identity, 'artifacts', 1),
                         self.provider.zip_path(9101), self.provider.zip_path(9102), self.provider.run])
        self.assertTrue(all(stream.closed for stream in self.provider.streams))

    def test_same_valid_receipt_different_valid_zip_rejected_before_decode(self):
        first = self.provider.raw[9101]
        second = zipped(self.provider.receipts[9101], year=2026)
        self.assertNotEqual(first, second)
        self.assertNotEqual(digest(first), digest(second))
        self.assertEqual(transport.decode_receipt(first), transport.decode_receipt(second))
        self.assertEqual(self.provider.artifacts[0]['digest'], digest(first))
        self.provider.raw[9101] = second
        self.reject_before_decode()

    def test_changed_valid_zip_is_accepted_only_with_matching_selected_listing_digest(self):
        second = zipped(self.provider.receipts[9101], method=zipfile.ZIP_DEFLATED)
        self.assertNotEqual(second, self.provider.raw[9101])
        self.provider.raw[9101] = second
        self.provider.artifacts[0]['digest'] = digest(second)
        self.assertTrue(self.collect()['audit']['complete'])

    def test_complete_collection_refuses_valid_receipt_when_archive_bytes_changed(self):
        self.provider.raw[9102] = zipped(self.provider.receipts[9102], year=2026)
        with self.assertRaisesRegex(ValueError, '^bounded collection failed$'):
            self.collect()
        self.assertEqual(self.provider.paths[-1], self.provider.zip_path(9102))

    def test_selected_missing_digest_is_not_replaced_by_receipt_field(self):
        del self.provider.artifacts[0]['digest']
        receipt = dict(self.provider.receipts[9101], digest=digest(self.provider.raw[9101]))
        self.provider.raw[9101] = zipped(receipt)
        self.reject_before_decode()

    def test_selected_digest_must_be_canonical_sha256_string(self):
        for invalid in (None, True, 1, {}, [], '', 'f'*64, 'sha512:'+'f'*128,
                        'SHA256:'+'f'*64, 'sha256:'+'A'*64, 'sha256:'+'a'*63,
                        'sha256:'+'a'*65, 'sha256:'+'g'*64, 'sha256:'+'f'*64+'\n'):
            with self.subTest(value=invalid):
                self.provider = Listings(self.plan)
                self.provider.artifacts[0]['digest'] = invalid
                self.reject_before_decode()

    def test_digest_is_bound_to_requested_selected_id_not_first_listing_row(self):
        self.provider.artifacts.reverse()
        self.provider.raw[9101] = zipped(self.provider.receipts[9101], year=2026)
        self.reject_before_decode(ident=9101)

    def test_archive_cannot_copy_other_selected_id_digest(self):
        self.provider.raw[9101] = self.provider.raw[9102]
        self.reject_before_decode(ident=9101)

    def test_correct_hash_does_not_make_wrong_receipt_group_a_success(self):
        self.provider.raw[9101] = self.provider.raw[9102]
        self.provider.artifacts[0]['digest'] = digest(self.provider.raw[9101])
        with self.assertRaises(ValueError):
            self.collect()

    def test_correct_hash_does_not_replace_current_attempt_identity(self):
        bad = copy.deepcopy(self.provider.receipts[9101])
        bad['identity']['run_attempt'] -= 1
        self.provider.raw[9101] = zipped(bad)
        self.provider.artifacts[0]['digest'] = digest(self.provider.raw[9101])
        result = self.collect()
        self.assertFalse(result['audit']['complete'])

    def test_correct_hash_does_not_replace_independent_plan_binding(self):
        bad = copy.deepcopy(self.provider.receipts[9101])
        bad['plan_sha256'] = '0' * 64
        self.provider.raw[9101] = zipped(bad)
        self.provider.artifacts[0]['digest'] = digest(self.provider.raw[9101])
        result = self.collect()
        self.assertFalse(result['audit']['complete'])

    def test_missing_current_sibling_fails_before_download_with_remaining_valid_digest(self):
        self.provider.artifacts.pop()
        with self.assertRaises(ValueError):
            self.collect()
        self.assertFalse(any(path.endswith('/zip') for path in self.provider.paths))

    def test_correct_hash_does_not_replace_successful_job(self):
        self.provider.jobs[0]['conclusion'] = 'failure'
        with mock.patch.object(transport, '_decode_receipt') as decode:
            with self.assertRaises(ValueError):
                self.collect()
            decode.assert_not_called()
        self.assertFalse(any(path.endswith('/zip') for path in self.provider.paths))

    def test_old_attempt_invalid_digest_is_ignored_when_current_siblings_exist(self):
        old = copy.deepcopy(self.provider.artifacts[0])
        old.update(id=9199, digest=None,
                   name=old['name'].replace('-7-', '-6-'))
        self.provider.artifacts.insert(0, old)
        self.assertTrue(self.collect()['audit']['complete'])
        self.assertNotIn(self.provider.zip_path(9199), self.provider.paths)

    def test_old_attempt_matching_digest_cannot_close_missing_current_sibling(self):
        self.provider.artifacts[0]['name'] = self.provider.artifacts[0]['name'].replace('-7-', '-6-')
        with self.assertRaises(ValueError):
            self.collect()
        self.assertFalse(any(path.endswith('/zip') for path in self.provider.paths))

    def test_duplicate_selected_artifact_fails_before_download_even_with_valid_digest(self):
        repeated = dict(self.provider.artifacts[0], id=9199)
        self.provider.artifacts.append(repeated)
        with self.assertRaises(ValueError):
            self.collect()
        self.assertFalse(any(path.endswith('/zip') for path in self.provider.paths))

    def test_digest_cannot_suppress_raw_archive_byte_budget(self):
        raw = self.provider.raw[9101]
        with mock.patch.object(transport, 'MAX_ZIP_BYTES', len(raw)-1):
            self.reject_before_decode()
        self.assertEqual(self.provider.streams[-1].final_position, len(raw))

    def test_digest_does_not_suppress_expanded_byte_budget(self):
        value = self.provider.receipts[9101]
        self.provider.raw[9101] = zipped(value, method=zipfile.ZIP_DEFLATED)
        self.provider.artifacts[0]['digest'] = digest(self.provider.raw[9101])
        adapter = self.filled()
        with mock.patch.object(transport, 'MAX_TOTAL_BYTES', adapter.total + len(self.provider.raw[9101]) + len(encoded(value))-1):
            with self.assertRaises(ValueError):
                adapter.download_receipt(9101)
        self.assertTrue(adapter.failed)
        self.assertTrue(all(stream.closed for stream in self.provider.streams))

    def test_provider_callback_cannot_replace_cached_listing_digest(self):
        adapter = self.filled()
        second = zipped(self.provider.receipts[9101], year=2026)
        def change(path):
            if path == self.provider.zip_path(9101):
                self.provider.raw[9101] = second
                self.provider.artifacts[0]['digest'] = digest(second)
        self.provider.hook = change
        self.reject_before_decode(adapter)

    def test_matching_archive_cannot_be_downloaded_twice_or_finish_partially(self):
        adapter = self.filled()
        adapter.download_receipt(9101)
        with mock.patch.object(transport, '_decode_receipt') as decode:
            with self.assertRaises(ValueError):
                adapter.download_receipt(9101)
            decode.assert_not_called()
        self.assertTrue(adapter.failed)
        adapter = self.filled()
        adapter.download_receipt(9101)
        with self.assertRaises(ValueError):
            adapter.finish()

    def test_digest_error_does_not_echo_digest_url_or_payload(self):
        self.provider.artifacts[0]['digest'] = 'private metadata secret '
        with self.assertRaisesRegex(ValueError, '^bounded collection failed$') as error:
            self.collect()
        self.assertNotIn('private', str(error.exception))


if __name__ == '__main__':
    unittest.main()
