"""Bounded inert stream/ZIP fixtures and a tiny local Git checkout, no network."""

import copy
import hashlib
import io
import json
from pathlib import Path
import socket
import stat
import struct
import subprocess
import tempfile
import unittest
from unittest import mock
import zipfile

import mutation_collect as collector
import mutation_metadata as metadata
import mutation_transport as transport

SOURCE = "CASES=[('amber',), ('blue',)]\nraise AssertionError('not executed')\n"


def encoded(value):
    return json.dumps(value, allow_nan=False).encode()


def zipped(value, name='receipt.json', mode=stat.S_IFREG | 0o600, **options):
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w', compression=options.pop('compression', zipfile.ZIP_DEFLATED)) as archive:
        entry = zipfile.ZipInfo(name)
        entry.external_attr = mode << 16
        entry.compress_type = options.pop('method', zipfile.ZIP_DEFLATED)
        entry.extra = options.pop('extra', b'')
        entry.comment = options.pop('member_comment', b'')
        archive.writestr(entry, value if isinstance(value, bytes) else encoded(value))
        archive.comment = options.pop('comment', b'')
        if options.pop('second', False):
            archive.writestr('other.json', b'{}')
    return out.getvalue()


class TrackedStream(io.BytesIO):
    def close(self):
        self.position = self.tell()
        super().close()


class Provider:
    def __init__(self, values):
        self.values = copy.deepcopy(values)
        self.calls, self.streams = [], []
        self.hook = None

    def open_read(self, path):
        self.calls.append(path)
        if self.hook:
            self.hook(path)
        value = self.values[path]
        if isinstance(value, list):
            value = value.pop(0)
        stream = TrackedStream(value)
        self.streams.append(stream)
        return stream


class Bounded(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='mimas-transport-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.git('init', '-q')
        self.git('config', 'user.name', 'inert fixture')
        self.git('config', 'user.email', 'fixture@example.invalid')
        (self.root / 'panel').mkdir()
        (self.root / 'panel/mutation_check.py').write_text(SOURCE)
        self.git('add', '.')
        self.git('commit', '-qm', 'base')
        base = self.git('rev-parse', 'HEAD')
        (self.root / 'readme').write_text('inert head')
        self.git('add', '.')
        self.git('commit', '-qm', 'head')
        head = self.git('rev-parse', 'HEAD')
        self.identity = dict(repository='fixture/project', event='pull_request', run_id=51,
                             run_attempt=3, base_sha=base, head_sha=head, tested_sha=head,
                             tested_tree_sha=self.git('rev-parse', 'HEAD^{tree}'))
        self.context = dict(event='pull_request', identity=self.identity,
                            api_head_sha='a'*40, checkout_mode='head')
        self.planner = dict(full='false', panel='true', mutations='all', docs='true')
        self.plan = collector.prepare(self.root, self.context, self.planner, max_groups=2)['plan']
        self.run_path = '/repos/fixture/project/actions/runs/51'
        self.snapshot = dict(id=51, run_attempt=3, head_sha='a'*40, event='pull_request',
                             repository={'full_name': 'fixture/project'},
                             url='https://api.github.com'+self.run_path)
        jobs, artifacts, self.raw_receipts = [], [], {}
        values = {self.run_path: encoded(self.snapshot)}
        root = 'https://api.github.com/repos/fixture/project/actions'
        for i, (group, names) in enumerate(self.plan['groups'].items(), 1):
            jobs.append(dict(id=100+i, run_id=51, head_sha='a'*40, name=metadata.job_name(group),
                             run_url=root+'/runs/51', url=root+f'/jobs/{100+i}',
                             status='completed', conclusion='success'))
            artifacts.append(dict(id=200+i, name=metadata.artifact_name(self.identity, group),
                                  workflow_run={'id': 51, 'head_sha': 'a'*40}, expired=False,
                                  archive_download_url='https://untrusted.invalid/ignored'))
            receipt = dict(version=1, identity=copy.deepcopy(self.identity), plan_sha256=self.plan['plan_sha256'],
                           group=group, job_id=100+i,
                           log='\n'.join([*('CAUGHT '+n for n in names), f'{len(names)}/{len(names)} panel mutations caught']))
            self.raw_receipts[200+i] = receipt
            values[f'/repos/fixture/project/actions/artifacts/{200+i}/zip'] = zipped(receipt)
            artifacts[-1]['digest'] = 'sha256:' + hashlib.sha256(values[f'/repos/fixture/project/actions/artifacts/{200+i}/zip']).hexdigest()
        self.jobs, self.artifacts = jobs, artifacts
        values[metadata.endpoint(self.identity,'jobs',1)] = encoded({'total_count':len(jobs),'jobs':jobs})
        values[metadata.endpoint(self.identity,'artifacts',1)] = encoded({'total_count':len(artifacts),'artifacts':artifacts})
        self.provider = Provider(values)

    def git(self, *args):
        return subprocess.run(['git', *args], cwd=self.root, capture_output=True,
                              text=True, check=True, timeout=10).stdout.strip()

    def run_collect(self, provider=None, **options):
        return transport.collect(self.root, self.context, self.planner,
                                 provider or self.provider, max_groups=2, **options)

    def replace_archive(self, ident, raw):
        """Change a semantic-test fixture and its independent listing together."""
        self.provider.values[f'/repos/fixture/project/actions/artifacts/{ident}/zip'] = raw
        next(row for row in self.artifacts if row['id'] == ident)['digest'] = 'sha256:' + hashlib.sha256(raw).hexdigest()
        self.provider.values[metadata.endpoint(self.identity,'artifacts',1)] = encoded({'total_count':len(self.artifacts),'artifacts':self.artifacts})

    def adapter(self):
        return transport.BoundedTransport(self.context, self.plan, self.provider)

    def fill(self, adapter):
        adapter.begin()
        adapter.request_json(metadata.endpoint(self.identity, 'jobs', 1))
        adapter.request_json(metadata.endpoint(self.identity, 'artifacts', 1))

    def test_complete_entrypoint_uses_only_bound_paths_and_closes(self):
        with mock.patch.object(socket, 'create_connection', side_effect=AssertionError('no network')):
            result = self.run_collect()
        self.assertTrue(result['audit']['complete'])
        self.assertEqual(self.provider.calls, [self.run_path,
                         metadata.endpoint(self.identity, 'jobs', 1),
                         metadata.endpoint(self.identity, 'artifacts', 1),
                         '/repos/fixture/project/actions/artifacts/201/zip',
                         '/repos/fixture/project/actions/artifacts/202/zip', self.run_path])
        self.assertTrue(all(s.closed for s in self.provider.streams))

    def test_pre_snapshot_identity_mismatches_refuse_before_listings(self):
        for field, value in [('id',52),('run_attempt',4),('head_sha','b'*40),('event','push'),
                             ('repository',{'full_name':'other/repo'}),('url','https://foreign.invalid')]:
            with self.subTest(field=field):
                snapshot = copy.deepcopy(self.snapshot); snapshot[field] = value
                self.provider.values[self.run_path] = encoded(snapshot)
                self.provider.calls.clear()
                with self.assertRaises(ValueError): self.run_collect()
                self.assertEqual(self.provider.calls, [self.run_path])

    def test_attempt_change_after_download_refuses_returned_success(self):
        changed = dict(self.snapshot, run_attempt=4)
        self.provider.values[self.run_path] = [encoded(self.snapshot), encoded(changed)]
        with self.assertRaises(ValueError): self.run_collect()
        self.assertEqual(self.provider.calls[-1], self.run_path)

    def test_non_pr_and_planned_skip_do_not_touch_provider(self):
        for event in ('push', 'workflow_dispatch'):
            p = dict(full='true', panel='true', mutations='all')
            result = transport.collect(None, {'event':event}, p, None)
            self.assertEqual(result['path'], 'legacy-all'); self.assertIsNone(result['audit'])
        result = transport.collect(None, {'event':'pull_request'},
                                   dict(full='false',panel='false',mutations='changed'),None)
        self.assertEqual(result['path'],'planned-skip'); self.assertIsNone(result['audit'])

    def test_allowlist_rejects_foreign_paths_before_provider(self):
        for path in ('https://api.github.com'+self.run_path, self.run_path+'?x=1',
                     metadata.endpoint(self.identity,'jobs',2),
                     '/repos/fixture/project/actions/runs/51/jobs?per_page=100&page=1',
                     '/repos/fixture/project/../secret',
                     metadata.endpoint(self.identity,'jobs',1)+'&filter=latest'):
            with self.subTest(path=path):
                t = self.adapter(); t.begin(); before = len(self.provider.calls)
                with self.assertRaises(ValueError): t.request_json(path)
                self.assertEqual(len(self.provider.calls), before)

    def test_repeated_page_refused(self):
        t = self.adapter(); t.begin(); path=metadata.endpoint(self.identity,'jobs',1)
        t.request_json(path)
        with self.assertRaises(ValueError): t.request_json(path)

    def test_extra_page_rejected_before_provider_after_complete_listing(self):
        t=self.adapter();t.begin();t.request_json(metadata.endpoint(self.identity,'jobs',1))
        before=len(self.provider.calls)
        with self.assertRaises(ValueError):t.request_json(metadata.endpoint(self.identity,'jobs',2))
        self.assertEqual(len(self.provider.calls),before)

    def test_invalid_page_count_or_repeated_ids_fail_early(self):
        path=metadata.endpoint(self.identity,'jobs',1)
        for body in ({'total_count':3,'jobs':self.jobs}, {'total_count':True,'jobs':self.jobs},
                     {'total_count':2,'jobs':[self.jobs[0],self.jobs[0]]}):
            with self.subTest(body=body):
                self.provider.values[path]=encoded(body)
                t=self.adapter();t.begin()
                with self.assertRaises(ValueError):t.request_json(path)

    def test_artifact_download_needs_all_valid_jobs_and_artifacts(self):
        t = self.adapter(); t.begin()
        with self.assertRaises(ValueError): t.download_receipt(201)
        self.assertEqual(self.provider.calls, [self.run_path])

    def test_artifact_ids_are_positive_selected_and_single_use(self):
        for ident in (True, 0, -1, 999, '201'):
            with self.subTest(ident=ident):
                t = self.adapter(); self.fill(t); before=len(self.provider.calls)
                with self.assertRaises(ValueError): t.download_receipt(ident)
                self.assertEqual(len(self.provider.calls), before)
        t=self.adapter();self.fill(t);t.download_receipt(201)
        with self.assertRaises(ValueError):t.download_receipt(201)

    def test_failed_or_missing_group_prevents_any_zip_request(self):
        self.jobs[0]['conclusion']='cancelled'
        self.provider.values[metadata.endpoint(self.identity,'jobs',1)] = encoded({'total_count':2,'jobs':self.jobs})
        with self.assertRaises(ValueError):self.run_collect()
        self.assertFalse(any(p.endswith('/zip') for p in self.provider.calls))

    def test_stale_artifact_never_replaces_current(self):
        self.artifacts[0]['name']=self.artifacts[0]['name'].replace('-3-', '-2-')
        self.provider.values[metadata.endpoint(self.identity,'artifacts',1)]=encoded({'total_count':2,'artifacts':self.artifacts})
        with self.assertRaises(ValueError):self.run_collect()
        self.assertFalse(any(p.endswith('/zip') for p in self.provider.calls))

    def test_oversized_raw_stream_stops_at_bound_and_closes(self):
        self.provider.values[self.run_path] = b' '*100
        with mock.patch.object(transport,'MAX_JSON_BYTES',20):
            with self.assertRaises(ValueError):self.run_collect()
        self.assertTrue(self.provider.streams[-1].closed)
        self.assertEqual(self.provider.streams[-1].position,21)

    def test_total_budget_counts_across_responses(self):
        with mock.patch.object(transport,'MAX_TOTAL_BYTES',len(encoded(self.snapshot))+5):
            with self.assertRaises(ValueError):self.run_collect()
        self.assertTrue(all(s.closed for s in self.provider.streams))

    def test_total_budget_includes_expanded_receipts_not_only_compressed(self):
        path='/repos/fixture/project/actions/artifacts/201/zip'
        self.replace_archive(201, zipped({'text':'a'*8000}))
        # Raw listing+archives fit this limit, but expansion does not.
        with mock.patch.object(transport,'MAX_TOTAL_BYTES',5000):
            with self.assertRaises(ValueError):self.run_collect()
        self.assertIn(path,self.provider.calls)
        self.assertTrue(all(s.closed for s in self.provider.streams))

    def test_provider_exception_redacted(self):
        def fail(_):raise RuntimeError('private service URL and credential')
        self.provider.hook=fail
        with self.assertRaisesRegex(ValueError,'^bounded collection failed$') as error:self.run_collect()
        self.assertNotIn('private',str(error.exception))

    def test_invalid_binary_stream_refused_and_closed(self):
        stream=io.StringIO('not bytes')
        provider=mock.Mock(); provider.open_read.return_value=stream
        with self.assertRaises(ValueError):self.run_collect(provider)
        self.assertTrue(stream.closed)

    def test_strict_listing_json_refuses_duplicate_nan_overflow_and_nondict(self):
        for raw in (b'{"id":51,"id":51}', b'{"x":NaN}', b'{"x":1e1000}', b'[]', b'\xff'):
            with self.subTest(raw=raw):
                self.provider.values[self.run_path]=raw
                with self.assertRaises(ValueError):self.run_collect()

    def test_finish_requires_complete_download_set_and_no_reuse(self):
        t=self.adapter();self.fill(t);t.download_receipt(201)
        with self.assertRaises(ValueError):t.finish()
        with self.assertRaises(ValueError):t.download_receipt(202)
        t=self.adapter();self.fill(t);t.download_receipt(201);t.download_receipt(202);t.finish()
        with self.assertRaises(ValueError):t.begin()
        with self.assertRaises(ValueError):t.finish()

    def test_nondeterministic_changed_selector_does_not_change_plan(self):
        self.planner['mutations']='changed'; calls=[]
        def selector(_):
            calls.append(1)
            return ['amber'] if len(calls)==1 else ['blue']
        with self.assertRaises(ValueError):self.run_collect(selector=selector)

    def test_checkout_change_during_final_snapshot_refuses_success(self):
        calls=[]
        def mutate(path):
            if path==self.run_path:
                calls.append(path)
                if len(calls)==2:(self.root/'readme').write_text('changed by final provider callback')
        self.provider.hook=mutate
        with self.assertRaises(ValueError):self.run_collect()

    def test_receipt_identity_cannot_replace_expected_context(self):
        bad=copy.deepcopy(self.raw_receipts[201]);bad['identity']['run_attempt']=2
        self.replace_archive(201, zipped(bad))
        result=self.run_collect();self.assertFalse(result['audit']['complete'])


class ReceiptArchives(unittest.TestCase):
    def test_stored_and_deflated_regular_single_json(self):
        for method in (zipfile.ZIP_STORED,zipfile.ZIP_DEFLATED):
            raw=zipped({'value':'inert'},method=method)
            self.assertEqual(transport.decode_receipt(raw),{'value':'inert'})

    def test_path_symlink_directory_extra_member_comment_refused(self):
        for options in ({'name':'../receipt.json'},{'name':'/receipt.json'},
                        {'name':'dir/receipt.json'},{'name':'receipt.json/'},
                        {'mode':stat.S_IFLNK|0o777},{'mode':stat.S_IFDIR|0o700},
                        {'second':True},{'comment':b'inert'}, {'member_comment':b'inert'},
                        {'extra':b'\x99\x00\x00\x00'}):
            with self.subTest(options=options):
                with self.assertRaises(ValueError):transport.decode_receipt(zipped({},**options))

    def test_dos_directory_flag_without_trailing_slash_is_refused(self):
        output=io.BytesIO()
        with zipfile.ZipFile(output,'w') as archive:
            entry=zipfile.ZipInfo('receipt.json')
            entry.create_system=0
            entry.external_attr=0x10
            archive.writestr(entry,b'{}')
        with self.assertRaises(ValueError):transport.decode_receipt(output.getvalue())

    def test_raw_and_expanded_limits_are_separate(self):
        raw=zipped({'text':'a'*10000})
        self.assertLess(len(raw),1000)
        with mock.patch.object(transport,'MAX_RECEIPT_BYTES',100):
            with self.assertRaises(ValueError):transport.decode_receipt(raw)
        with mock.patch.object(transport,'MAX_ZIP_BYTES',10):
            with self.assertRaises(ValueError):transport.decode_receipt(raw)

    def test_corrupt_crc_invalid_json_and_extra_framing_refused(self):
        raw=zipped(b'{"inert":true}',method=zipfile.ZIP_STORED)
        broken=raw.replace(b'{"inert":true}',b'{"inert":null}',1)
        for value in (broken,b'not ZIP',raw+b'ignored',b'prefix'+raw,zipped(b'{broken'),
                      zipped(b'{"x":1,"x":2}'),zipped(b'{"x":NaN}'),zipped(b'{"x":1e1000}')):
            with self.subTest(value=value[:10]):
                with self.assertRaises(ValueError):transport.decode_receipt(value)

    def test_interstitial_payload_before_directory_is_refused(self):
        raw=zipped({'value':'inert'})
        offset=struct.unpack_from('<L',raw,len(raw)-6)[0]
        padded=bytearray(raw[:offset]+b'GAP!'+raw[offset:])
        struct.pack_into('<L',padded,len(padded)-6,offset+4)
        with self.assertRaises(ValueError):transport.decode_receipt(bytes(padded))

    def test_unsupported_compression_refused(self):
        with self.assertRaises(ValueError):transport.decode_receipt(zipped({},method=zipfile.ZIP_BZIP2))


if __name__ == '__main__':
    unittest.main()
