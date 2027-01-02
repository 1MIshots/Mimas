"""Raw artifact-integrity fixtures; receipt identity is checked independently.

Only tiny inert Git/ZIP data and injected byte providers are used. No network,
credential, mutation runner, Go command or workflow is executed.
"""

import copy
import hashlib
import zipfile
import unittest
from unittest import mock

import mutation_metadata as metadata
import mutation_transport as transport
import test_mutation_transport as fixtures


class ArchiveDigest(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.Bounded()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def list_artifacts(self):
        f = self.fixture
        f.provider.values[metadata.endpoint(f.identity, 'artifacts', 1)] = fixtures.encoded(
            {'total_count': len(f.artifacts), 'artifacts': f.artifacts})

    def test_exact_raw_digest_accepts_complete_collection(self):
        f = self.fixture
        with mock.patch.object(transport, '_decode_receipt', wraps=transport._decode_receipt) as decode:
            result = f.run_collect()
        self.assertTrue(result['audit']['complete'])
        self.assertEqual(decode.call_count, 2)
        self.assertEqual(result['plan'], f.plan)

    def test_same_valid_receipt_different_valid_zip_refused_before_decode(self):
        f = self.fixture
        path = '/repos/fixture/project/actions/artifacts/201/zip'
        original = f.provider.values[path]
        different = fixtures.zipped(f.raw_receipts[201], method=zipfile.ZIP_STORED)
        self.assertNotEqual(original, different)
        self.assertEqual(transport.decode_receipt(original), transport.decode_receipt(different))
        self.assertTrue(f.run_collect()['audit']['complete'])
        f.provider.values[path] = different  # keep selected listing digest of original
        with mock.patch.object(transport, '_decode_receipt') as decode:
            with self.assertRaisesRegex(ValueError, '^bounded collection failed$'):
                f.run_collect()
        decode.assert_not_called()
        self.assertTrue(all(stream.closed for stream in f.provider.streams))

    def test_missing_and_noncanonical_digest_refused_before_download(self):
        values = [None, '', True, 17, [], {}, '0'*64, 'sha256:'+'0'*63,
                  'sha256:'+'0'*65, 'sha256:'+'G'*64, 'sha256:'+'A'*64,
                  'SHA256:'+'0'*64, 'sha512:'+'0'*64, ' sha256:'+'0'*64,
                  'sha256:'+'0'*64+'\n']
        f = self.fixture
        for digest in values:
            with self.subTest(digest=digest):
                f.artifacts[0]['digest'] = digest
                self.list_artifacts()
                f.provider.calls.clear()
                with mock.patch.object(transport, '_decode_receipt') as decode:
                    with self.assertRaises(ValueError):
                        f.run_collect()
                decode.assert_not_called()
                self.assertFalse(any(path.endswith('/zip') for path in f.provider.calls))
        del f.artifacts[0]['digest']
        self.list_artifacts()
        f.provider.calls.clear()
        with self.assertRaises(ValueError):
            f.run_collect()
        self.assertFalse(any(path.endswith('/zip') for path in f.provider.calls))

    def test_other_selected_id_digest_cannot_satisfy_requested_id(self):
        f = self.fixture
        self.assertNotEqual(f.artifacts[0]['digest'], f.artifacts[1]['digest'])
        f.artifacts[0]['digest'] = f.artifacts[1]['digest']
        self.list_artifacts()
        with mock.patch.object(transport, '_decode_receipt') as decode:
            with self.assertRaises(ValueError):
                f.run_collect()
        decode.assert_not_called()

    def test_receipt_digest_field_cannot_replace_missing_listing_digest(self):
        f = self.fixture
        receipt = copy.deepcopy(f.raw_receipts[201])
        receipt['digest'] = f.artifacts[0]['digest']
        f.replace_archive(201, fixtures.zipped(receipt))
        del f.artifacts[0]['digest']
        self.list_artifacts()
        f.provider.calls.clear()
        with mock.patch.object(transport, '_decode_receipt') as decode:
            with self.assertRaises(ValueError):
                f.run_collect()
        decode.assert_not_called()
        self.assertFalse(any(path.endswith('/zip') for path in f.provider.calls))

    def test_prior_attempt_with_bad_digest_is_ignored(self):
        f = self.fixture
        old = copy.deepcopy(f.artifacts[0])
        old.update(id=777, name=old['name'].replace('-3-', '-2-'), digest=None)
        f.artifacts.insert(0, old)
        self.list_artifacts()
        self.assertTrue(f.run_collect()['audit']['complete'])
        self.assertNotIn('/repos/fixture/project/actions/artifacts/777/zip', f.provider.calls)

    def test_matching_hash_does_not_make_wrong_receipt_identity_valid(self):
        f = self.fixture
        receipt = copy.deepcopy(f.raw_receipts[201])
        receipt['job_id'] = 999
        f.replace_archive(201, fixtures.zipped(receipt))
        with mock.patch.object(transport, '_decode_receipt', wraps=transport._decode_receipt) as decode:
            result = f.run_collect()
        self.assertEqual(decode.call_count, 2)
        self.assertFalse(result['audit']['complete'])

    def test_matched_digest_still_requires_valid_zip(self):
        f = self.fixture
        f.replace_archive(201, b'inert not ZIP')
        with mock.patch.object(transport, '_decode_receipt', wraps=transport._decode_receipt) as decode:
            with self.assertRaises(ValueError):
                f.run_collect()
        self.assertEqual(decode.call_count, 1)

    def test_mismatch_poisoned_adapter_cannot_finish_or_resume(self):
        f = self.fixture
        f.artifacts[0]['digest'] = 'sha256:'+'0'*64
        self.list_artifacts()
        adapter = f.adapter()
        f.fill(adapter)
        with self.assertRaisesRegex(ValueError, '^invalid receipt download$'):
            adapter.download_receipt(201)
        before = list(f.provider.calls)
        self.assertTrue(adapter.failed)
        for action in (adapter.finish, lambda: adapter.download_receipt(202)):
            with self.assertRaises(ValueError):
                action()
        self.assertEqual(f.provider.calls, before)

    def test_listing_digest_bound_to_cached_snapshot_not_later_provider_values(self):
        f = self.fixture
        adapter = f.adapter()
        f.fill(adapter)
        path = '/repos/fixture/project/actions/artifacts/201/zip'
        different = fixtures.zipped(f.raw_receipts[201], method=zipfile.ZIP_STORED)
        f.replace_archive(201, different)  # changes future API response, not cached listing
        self.assertEqual(f.artifacts[0]['digest'], 'sha256:'+hashlib.sha256(different).hexdigest())
        with mock.patch.object(transport, '_decode_receipt') as decode:
            with self.assertRaises(ValueError):
                adapter.download_receipt(201)
        decode.assert_not_called()


if __name__ == '__main__':
    unittest.main()
