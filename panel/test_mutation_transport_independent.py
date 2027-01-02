"""Independent inert byte-provider and attempt-snapshot contract scenarios.

The tiny runner source is only parsed as data; no real mutation, HTTP, Go,
credential, database or workflow is executed. ZIP members are kept in memory.
"""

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
import mutation_partition as partition
import mutation_transport as transport

SOURCE = "CASES = [('inert orange',), ('inert violet',)]\nraise AssertionError('not executable')\n"
PLANNER = {"full": "false", "panel": "true", "mutations": "all", "ui": "false"}
API_SHA = "9" * 40


def encoded(value):
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode("utf-8")


def archive(value, *, name="receipt.json", extra=None, mode=None, compression=zipfile.ZIP_STORED,
            descriptor=False):
    class Nonseekable(io.BytesIO):
        def seek(inner, *args):
            raise io.UnsupportedOperation("inert nonseekable fixture")
    output = Nonseekable() if descriptor else io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=compression) as z:
        info = zipfile.ZipInfo(name)
        info.compress_type = compression
        if mode is not None:
            info.create_system = 3
            info.external_attr = mode << 16
        z.writestr(info, value if isinstance(value, bytes) else encoded(value))
        if extra is not None:
            z.writestr("unrelated.txt", extra)
    return output.getvalue()


class ObservedStream(io.BytesIO):
    def __init__(self, value):
        super().__init__(value)
        self.sizes = []
        self.was_closed = False

    def read(self, size=-1):
        self.sizes.append(size)
        return super().read(size)

    def close(self):
        self.was_closed = True
        super().close()


class InertProvider:
    def __init__(self, plan):
        self.identity = copy.deepcopy(plan["identity"])
        identity = self.identity
        repo = identity["repository"]
        runid = identity["run_id"]
        self.run_path = f"/repos/{repo}/actions/runs/{runid}"
        self.run = {"id": runid, "run_attempt": identity["run_attempt"],
                    "head_sha": API_SHA, "event": "pull_request",
                    "repository": {"full_name": repo},
                    "url": f"https://api.github.com/repos/{repo}/actions/runs/{runid}"}
        self.final_run = None
        self.run_reads = 0
        self.paths, self.streams = [], []
        self.data = {}
        self.jobs, self.artifacts, self.receipts = [], [], {}
        api = f"https://api.github.com/repos/{repo}/actions"
        for number, (group, names) in enumerate(plan["groups"].items(), 1):
            jobid, artifactid = 1100 + number, 2200 + number
            self.jobs.append({"id": jobid, "run_id": runid, "head_sha": API_SHA,
                              "run_url": api + f"/runs/{runid}",
                              "url": api + f"/jobs/{jobid}",
                              "name": metadata.job_name(group),
                              "status": "completed", "conclusion": "success"})
            self.artifacts.append({"id": artifactid, "name": metadata.artifact_name(identity, group),
                                   "expired": False,
                                   "workflow_run": {"id": runid, "head_sha": API_SHA},
                                   "archive_download_url": "https://unrelated.invalid/never-read"})
            receipt = {"version": 1, "plan_sha256": plan["plan_sha256"],
                       "identity": copy.deepcopy(identity), "group": group,
                       "job_id": jobid,
                       "log": "\n".join([*("CAUGHT " + name for name in names),
                                          f"{len(names)}/{len(names)} panel mutations caught"])}
            self.receipts[artifactid] = receipt
            self.data[self.zip_path(artifactid)] = archive(receipt)
            self.artifacts[-1]["digest"] = "sha256:" + hashlib.sha256(self.data[self.zip_path(artifactid)]).hexdigest()
        self.refresh_pages()

    def zip_path(self, ident):
        return f"/repos/{self.identity['repository']}/actions/artifacts/{ident}/zip"

    def put_archive(self, ident, raw):
        """Bind semantic-test bytes to the separately supplied listing."""
        self.data[self.zip_path(ident)] = raw
        next(row for row in self.artifacts if row["id"] == ident)["digest"] = "sha256:" + hashlib.sha256(raw).hexdigest()
        self.refresh_pages()

    def refresh_pages(self):
        for kind in ("jobs", "artifacts"):
            items = getattr(self, kind)
            for i in range(max(1, (len(items) + 99) // 100)):
                self.data[metadata.endpoint(self.identity, kind, i + 1)] = encoded(
                    {"total_count": len(items), kind: items[100 * i:100 * (i + 1)]})

    def open_read(self, path):
        self.paths.append(path)
        if path == self.run_path:
            self.run_reads += 1
            body = self.run if self.run_reads == 1 or self.final_run is None else self.final_run
            value = body if isinstance(body, bytes) else encoded(body)
        else:
            if path not in self.data:
                raise AssertionError("unexpected read path")
            value = self.data[path]
        stream = ObservedStream(value)
        self.streams.append(stream)
        return stream


class IndependentTransport(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mimas-transport-independent-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "inert fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.root / "panel").mkdir()
        (self.root / "panel/mutation_check.py").write_text(SOURCE, encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "base fixture")
        base = self.git("rev-parse", "HEAD").strip()
        (self.root / "readme.txt").write_text("independent head\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "head fixture")
        head = self.git("rev-parse", "HEAD").strip()
        self.identity = {"repository": "inert/project", "event": "pull_request",
                         "base_sha": base, "head_sha": head, "tested_sha": head,
                         "tested_tree_sha": self.git("rev-parse", "HEAD^{tree}").strip(),
                         "run_id": 7281, "run_attempt": 4}
        self.context = {"event": "pull_request", "identity": self.identity,
                        "api_head_sha": API_SHA, "checkout_mode": "head"}
        self.planner = copy.deepcopy(PLANNER)
        manifest = partition.expected_manifest(SOURCE)
        self.plan = partition.build_plan(manifest, copy.deepcopy(manifest),
                                         self.planner, self.identity, 2)
        self.provider = InertProvider(self.plan)

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True,
                              capture_output=True, text=True, timeout=10).stdout

    def invoke(self, provider=None, **kwargs):
        options = dict(selector=None, max_groups=2)
        options.update(kwargs)
        return transport.collect(self.root, self.context, self.planner,
                                 self.provider if provider is None else provider, **options)

    def assert_rejected(self, provider=None, **kwargs):
        try:
            result = self.invoke(provider, **kwargs)
        except (ValueError, KeyError, TypeError, OSError):
            return
        self.assertIs(result.get("audit", {}).get("complete"), False, result)

    def test_exact_attempt_reads_separate_artifact_ids_and_closes_every_stream(self):
        with mock.patch.object(socket, "create_connection", side_effect=AssertionError("no network")):
            result = self.invoke()
        self.assertTrue(result["audit"]["complete"], result)
        p = self.provider
        self.assertEqual(p.paths, [p.run_path, metadata.endpoint(self.identity, "jobs", 1),
                                  metadata.endpoint(self.identity, "artifacts", 1),
                                  p.zip_path(2201), p.zip_path(2202), p.run_path])
        self.assertTrue(all(s.was_closed for s in p.streams))
        self.assertTrue(all(size > 0 for s in p.streams for size in s.sizes))
        self.assertTrue(all(not path.startswith("https:") for path in p.paths))

    def test_all_mode_keeps_inventory_independent_of_global_full(self):
        for full in ("true", "false"):
            with self.subTest(full=full):
                self.planner["full"] = full
                manifest = partition.expected_manifest(SOURCE)
                plan = partition.build_plan(manifest, manifest, self.planner, self.identity, 2)
                result = self.invoke(InertProvider(plan), selector=lambda _: self.fail("selector called"))
                self.assertTrue(result["audit"]["complete"], result)
                self.assertEqual(result["audit"]["expected"], 2)

    def test_changed_empty_is_one_completed_group_not_a_skip(self):
        self.planner["mutations"] = "changed"
        manifest = partition.expected_manifest(SOURCE, [])
        plan = partition.build_plan(manifest, manifest, self.planner, self.identity, 2)
        result = self.invoke(InertProvider(plan), selector=lambda _: [])
        self.assertTrue(result["audit"]["complete"], result)
        self.assertEqual(result["audit"]["groups"], 1)
        self.assertEqual(result["audit"]["expected"], 0)

    def test_legacy_and_planned_skip_do_not_read_provider_or_claim_verdict(self):
        class Never:
            def open_read(inner, path):
                self.fail("non-grouped path read provider")
        for event, plan, expected in (
            ("push", dict(PLANNER, full="true"), "legacy-all"),
            ("workflow_dispatch", dict(PLANNER, full="true"), "legacy-all"),
            ("pull_request", dict(PLANNER, panel="false", mutations="changed"), "planned-skip"),
        ):
            with self.subTest(event=event):
                result = transport.collect(self.root, {"event": event}, plan, Never())
                self.assertEqual(result["path"], expected)
                self.assertIsNone(result["audit"])
                self.assertNotIn("complete", result)

    def test_invalid_initial_snapshot_stops_before_job_or_artifact_read(self):
        changes = {"id": 99, "run_attempt": 5, "head_sha": "1" * 40,
                   "event": "push", "repository": {"full_name": "other/project"},
                   "url": "https://unrelated.invalid/never-read"}
        for key, value in changes.items():
            with self.subTest(field=key):
                p = InertProvider(self.plan)
                p.run[key] = value
                self.assert_rejected(p)
                self.assertEqual(p.paths, [p.run_path])
                self.assertTrue(p.streams[0].was_closed)

    def test_attempt_change_after_last_download_never_becomes_complete(self):
        p = self.provider
        p.final_run = dict(p.run, run_attempt=5)
        self.assert_rejected()
        self.assertEqual(p.paths[-1], p.run_path)
        self.assertEqual(p.run_reads, 2)
        self.assertTrue(all(s.was_closed for s in p.streams))

    def test_post_snapshot_head_repo_event_or_run_changes_are_refused(self):
        for key, value in {"id": 888, "head_sha": "2" * 40, "event": "push",
                           "repository": {"full_name": "other/project"},
                           "url": "https://unrelated.invalid/never-read"}.items():
            with self.subTest(field=key):
                p = InertProvider(self.plan)
                p.final_run = dict(p.run, **{key: value})
                self.assert_rejected(p)
                self.assertEqual(p.paths[-1], p.run_path)

    def test_bool_attempt_is_not_integer_attempt(self):
        self.provider.run["run_attempt"] = True
        self.assert_rejected()

    def test_duplicate_json_keys_and_nan_are_refused_before_listing(self):
        for body in (b'{"id":1,"id":2}', b'{"id":NaN}', b'[]', b'null', b'\xff'):
            with self.subTest(body=body):
                p = InertProvider(self.plan)
                p.run = body
                self.assert_rejected(p)
                self.assertEqual(p.paths, [p.run_path])
                self.assertTrue(p.streams[0].was_closed)

    def test_listing_total_mismatch_fails_before_download(self):
        path = metadata.endpoint(self.identity, "jobs", 1)
        self.provider.data[path] = encoded({"total_count": 3, "jobs": self.provider.jobs})
        self.assert_rejected()
        self.assertFalse(any(path.endswith("/zip") for path in self.provider.paths))

    def test_non_success_group_fails_before_any_download(self):
        self.provider.jobs[0]["conclusion"] = "cancelled"
        self.provider.refresh_pages()
        self.assert_rejected()
        self.assertFalse(any(path.endswith("/zip") for path in self.provider.paths))

    def test_prior_artifact_visible_in_run_list_is_never_downloaded(self):
        p = self.provider
        old = copy.deepcopy(p.artifacts[0])
        old["id"] = 9999
        old["name"] = old["name"].replace("-4-", "-3-")
        p.artifacts.insert(0, old)
        p.refresh_pages()
        result = self.invoke()
        self.assertTrue(result["audit"]["complete"], result)
        self.assertNotIn(p.zip_path(9999), p.paths)

    def test_unknown_or_duplicate_current_artifact_is_not_requested(self):
        for duplicate in (True, False):
            with self.subTest(duplicate=duplicate):
                p = InertProvider(self.plan)
                extra = copy.deepcopy(p.artifacts[0])
                extra["id"] = 9999
                if not duplicate:
                    extra["name"] = extra["name"].replace("group-001", "group-foreign")
                p.artifacts.append(extra)
                p.refresh_pages()
                self.assert_rejected(p)
                self.assertFalse(any(path.endswith("/zip") for path in p.paths))

    def test_receipt_identity_or_group_cannot_select_another_download(self):
        for change in ("attempt", "group", "job", "plan"):
            with self.subTest(change=change):
                p = InertProvider(self.plan)
                receipt = copy.deepcopy(p.receipts[2201])
                if change == "attempt":
                    receipt["identity"]["run_attempt"] = 3
                elif change == "group":
                    receipt["group"] = "group-002"
                elif change == "job":
                    receipt["job_id"] = 1102
                else:
                    receipt["plan_sha256"] = "0" * 64
                p.put_archive(2201, archive(receipt))
                self.assert_rejected(p)
                self.assertTrue(all(path in {p.run_path, p.zip_path(2201), p.zip_path(2202),
                                            metadata.endpoint(self.identity, "jobs", 1),
                                            metadata.endpoint(self.identity, "artifacts", 1)} for path in p.paths))

    def test_zip_extra_member_and_nonexact_member_name_are_refused(self):
        variants = [archive(self.provider.receipts[2201], extra=b"inert"),
                    archive(self.provider.receipts[2201], name="nested/receipt.json"),
                    archive(self.provider.receipts[2201], name="../receipt.json"),
                    archive(self.provider.receipts[2201], name="/receipt.json"),
                    archive(self.provider.receipts[2201], name="receipt.json/")]
        for value in variants:
            with self.subTest(size=len(value)):
                p = InertProvider(self.plan)
                p.put_archive(2201, value)
                self.assert_rejected(p)
                self.assertTrue(all(s.was_closed for s in p.streams))

    def test_zip_symlink_or_directory_is_not_a_regular_receipt(self):
        for mode in (stat.S_IFLNK | 0o777, stat.S_IFDIR | 0o755):
            with self.subTest(mode=mode):
                p = InertProvider(self.plan)
                p.put_archive(2201, archive(p.receipts[2201], mode=mode))
                self.assert_rejected(p)

    def test_corrupt_zip_or_receipt_json_is_not_accepted(self):
        for value in (b"not a ZIP", archive(b'{"version":1,"version":1}'),
                      archive(b'{"value":NaN}'), archive(b'[]'), archive(b'\xff')):
            with self.subTest(size=len(value)):
                p = InertProvider(self.plan)
                p.put_archive(2201, value)
                self.assert_rejected(p)
                self.assertTrue(all(s.was_closed for s in p.streams))

    def test_missing_group_summary_cannot_close_group(self):
        self.provider.receipts[2201]["log"] = "CAUGHT inert orange"
        self.provider.put_archive(2201, archive(self.provider.receipts[2201]))
        self.assert_rejected()


    def test_listing_byte_bound_closes_stream_without_reading_whole_payload(self):
        path = metadata.endpoint(self.identity, "jobs", 1)
        self.provider.data[path] = b" " * (transport.MAX_JSON_BYTES + 100)
        self.assert_rejected()
        stream = self.provider.streams[-1]
        self.assertTrue(stream.was_closed)
        self.assertTrue(all(0 < n <= transport.READ_CHUNK for n in stream.sizes))
        self.assertLessEqual(len(stream.sizes), transport.MAX_JSON_BYTES // transport.READ_CHUNK + 2)

    def test_zip_byte_bound_rejects_before_archive_decode(self):
        self.provider.put_archive(2201, b"x" * (transport.MAX_ZIP_BYTES + 1))
        self.assert_rejected()
        self.assertTrue(all(s.was_closed for s in self.provider.streams))

    def test_expanded_receipt_bound_rejects_small_compressed_archive(self):
        body = b" " * (transport.MAX_RECEIPT_BYTES + 1)
        self.provider.put_archive(2201, archive(body, compression=zipfile.ZIP_DEFLATED))
        self.assertLess(len(self.provider.data[self.provider.zip_path(2201)]), transport.MAX_ZIP_BYTES)
        self.assert_rejected()
        self.assertTrue(all(s.was_closed for s in self.provider.streams))

    def test_allowlist_direct_calls_reject_before_provider_is_opened(self):
        run_path = self.provider.run_path
        for path in ("https://api.github.com" + run_path,
                     run_path + "/jobs?per_page=100&page=1",
                     run_path + "/attempts/3/jobs?per_page=100&page=1",
                     metadata.endpoint(self.identity, "jobs", 1) + "&filter=latest",
                     metadata.endpoint(self.identity, "jobs", 1).replace("page=1", "page=0")):
            with self.subTest(path=path):
                p = InertProvider(self.plan)
                adapter = transport.BoundedTransport(self.context, self.plan, p)
                adapter.begin()
                before = list(p.paths)
                with self.assertRaises((ValueError, KeyError, TypeError)):
                    adapter.request_json(path)
                self.assertEqual(p.paths, before)
        for ident in (True, 0, -1, "2201", 9999):
            with self.subTest(artifact=ident):
                p = InertProvider(self.plan)
                adapter = transport.BoundedTransport(self.context, self.plan, p)
                adapter.begin()
                for kind in ("jobs", "artifacts"):
                    adapter.request_json(metadata.endpoint(self.identity, kind, 1))
                before = list(p.paths)
                with self.assertRaises((ValueError, KeyError, TypeError)):
                    adapter.download_receipt(ident)
                self.assertEqual(p.paths, before)

    def test_total_byte_budget_is_enforced_even_when_each_read_is_small(self):
        adapter = transport.BoundedTransport(self.context, self.plan, self.provider)
        adapter.begin()
        # Only adapter reads are exercised here; no incomplete listing is
        # passed to receipt validation. Legitimate page strings differ each time.
        for page in range(1, 21):
            rows = [dict(self.provider.jobs[0], id=10000 + (page - 1) * 100 + n) for n in range(100)]
            body = encoded({"total_count": 2000, "jobs": rows})
            padded = body + b" " * (transport.MAX_JSON_BYTES - len(body))
            self.provider.data[metadata.endpoint(self.identity, "jobs", page)] = padded
        with self.assertRaises((ValueError, KeyError, TypeError)):
            for page in range(1, 21):
                adapter.request_json(metadata.endpoint(self.identity, "jobs", page))
        self.assertGreaterEqual(len(self.provider.paths), 16)
        self.assertLessEqual(len(self.provider.paths), 18)
        self.assertTrue(all(s.was_closed for s in self.provider.streams))


    def test_prefixed_trailing_and_commented_zip_frames_are_refused(self):
        value = archive(self.provider.receipts[2201])
        for changed in (b"inert prefix" + value, value + b"inert suffix",
                        value[:-2] + b"\x01\x00" + b"x"):
            with self.subTest(length=len(changed)):
                p = InertProvider(self.plan)
                p.put_archive(2201, changed)
                self.assert_rejected(p)

    def test_member_crc_error_and_unsupported_compression_are_refused(self):
        value = bytearray(archive(self.provider.receipts[2201]))
        name_len, extra_len = struct.unpack_from("<HH", value, 26)
        content_start = 30 + name_len + extra_len
        value[content_start] ^= 1  # bounded inert receipt, not executable
        for changed in (bytes(value), archive(self.provider.receipts[2201], compression=zipfile.ZIP_BZIP2)):
            with self.subTest(length=len(changed)):
                p = InertProvider(self.plan)
                p.put_archive(2201, changed)
                self.assert_rejected(p)

    def test_non_binary_or_oversized_provider_chunk_closes_and_sanitizes_error(self):
        outer = self
        for bad in ("untrusted provider text", b"x" * (transport.READ_CHUNK + 1)):
            with self.subTest(type=type(bad).__name__):
                class BadStream(ObservedStream):
                    def read(inner, size=-1):
                        inner.sizes.append(size)
                        return bad
                class BadProvider:
                    def open_read(inner, path):
                        outer.assertEqual(path, outer.provider.run_path)
                        inner.stream = BadStream(b"")
                        return inner.stream
                provider = BadProvider()
                with self.assertRaises(ValueError) as error:
                    self.invoke(provider)
                self.assertTrue(provider.stream.was_closed)
                self.assertEqual(str(error.exception), "bounded collection failed")
                self.assertNotIn("untrusted", str(error.exception))

    def test_provider_read_exception_closes_and_does_not_expose_raw_detail(self):
        class Raising(ObservedStream):
            def read(inner, size=-1):
                raise RuntimeError("private synthetic provider detail")
        class Provider:
            def open_read(inner, path):
                inner.stream = Raising(b"")
                return inner.stream
        p = Provider()
        with self.assertRaises(ValueError) as error:
            self.invoke(p)
        self.assertTrue(p.stream.was_closed)
        self.assertEqual(str(error.exception), "bounded collection failed")

    def test_overflowing_json_float_is_rejected_even_in_unrelated_field(self):
        p = self.provider
        raw = encoded(p.run)
        p.run = raw[:-1] + b',"inert_extra":1e9999}'
        self.assert_rejected()
        self.assertEqual(p.paths, [p.run_path])

    def test_second_changed_selector_result_cannot_replace_the_original_plan(self):
        self.planner["mutations"] = "changed"
        manifest = partition.expected_manifest(SOURCE, ["inert orange"])
        plan = partition.build_plan(manifest, manifest, self.planner, self.identity, 2)
        provider = InertProvider(plan)
        calls = []
        def selector(snapshot):
            calls.append(snapshot)
            return ["inert orange"] if len(calls) == 1 else ["inert violet"]
        self.assert_rejected(provider, selector=selector)
        self.assertEqual(len(calls), 2)
        # A nondeterministic trusted selector is rejected, even though its
        # old known IDs may already have been read; it can never set a new ID.
        self.assertTrue(all(path in {provider.run_path, provider.zip_path(2201),
                                    metadata.endpoint(self.identity, "jobs", 1),
                                    metadata.endpoint(self.identity, "artifacts", 1)}
                            for path in provider.paths))

    def test_finish_is_single_use_and_failed_adapter_cannot_resume(self):
        p = self.provider
        adapter = transport.BoundedTransport(self.context, self.plan, p)
        adapter.begin()
        for kind in ("jobs", "artifacts"):
            adapter.request_json(metadata.endpoint(self.identity, kind, 1))
        for ident in (2201, 2202):
            adapter.download_receipt(ident)
        adapter.finish()
        before = list(p.paths)
        for action in (adapter.begin, adapter.finish,
                       lambda: adapter.request_json(metadata.endpoint(self.identity, "jobs", 2)),
                       lambda: adapter.download_receipt(2201)):
            with self.assertRaises(ValueError):
                action()
            self.assertEqual(p.paths, before)


    def test_two_page_jobs_and_artifacts_are_collected_to_exact_end(self):
        p = self.provider
        for number in range(99):
            job = copy.deepcopy(p.jobs[0])
            job.update(id=10000 + number, name="inert-unrelated-" + str(number),
                       url=f"https://api.github.com/repos/inert/project/actions/jobs/{10000 + number}")
            p.jobs.append(job)
            item = copy.deepcopy(p.artifacts[0])
            item.update(id=20000 + number, name="inert-unrelated-" + str(number))
            p.artifacts.append(item)
        p.refresh_pages()
        result = self.invoke()
        self.assertTrue(result["audit"]["complete"], result)
        self.assertIn(metadata.endpoint(self.identity, "jobs", 2), p.paths)
        self.assertIn(metadata.endpoint(self.identity, "artifacts", 2), p.paths)
        self.assertNotIn(metadata.endpoint(self.identity, "jobs", 3), p.paths)
        self.assertEqual([s for s in p.paths if s.endswith("/zip")], [p.zip_path(2201), p.zip_path(2202)])

    def test_finish_cannot_claim_success_without_all_selected_downloads(self):
        p = self.provider
        adapter = transport.BoundedTransport(self.context, self.plan, p)
        adapter.begin()
        for kind in ("jobs", "artifacts"):
            adapter.request_json(metadata.endpoint(self.identity, kind, 1))
        adapter.download_receipt(2201)
        before = list(p.paths)
        with self.assertRaises(ValueError):
            adapter.finish()
        self.assertEqual(p.paths, before)
        with self.assertRaises(ValueError):
            adapter.download_receipt(2202)
        self.assertEqual(p.paths, before)


    def test_expanded_receipts_cannot_bypass_the_cumulative_session_budget(self):
        p = self.provider
        for ident, receipt in p.receipts.items():
            body = encoded(receipt)
            padded = body + b" " * (5000 - len(body))
            p.put_archive(ident, archive(padded, compression=zipfile.ZIP_DEFLATED))
        raw_total = 2 * len(encoded(p.run)) + sum(len(value) for value in p.data.values())
        # Every raw provider response fits together. The inflated receipt
        # material must also be charged, even when it is mostly JSON whitespace.
        with mock.patch.object(transport, "MAX_TOTAL_BYTES", raw_total + 1000):
            self.assert_rejected()
        self.assertTrue(all(s.was_closed for s in p.streams))


    def test_final_run_snapshot_is_charged_to_the_same_byte_budget(self):
        p = self.provider
        raw_total = 2 * len(encoded(p.run)) + sum(len(value) for value in p.data.values())
        expanded_total = sum(len(encoded(receipt)) for receipt in p.receipts.values())
        with mock.patch.object(transport, "MAX_TOTAL_BYTES", raw_total + expanded_total - 1):
            self.assert_rejected()
        self.assertEqual(p.run_reads, 2)
        self.assertEqual(p.paths[-1], p.run_path)
        self.assertTrue(all(s.was_closed for s in p.streams))

    def test_changed_page_total_or_repeated_id_fails_incrementally(self):
        for change in ("total", "id"):
            with self.subTest(change=change):
                p = InertProvider(self.plan)
                original = copy.deepcopy(p.jobs[0])
                rows = [dict(original, id=10000+n) for n in range(100)]
                page_one = metadata.endpoint(self.identity, "jobs", 1)
                page_two = metadata.endpoint(self.identity, "jobs", 2)
                p.data[page_one] = encoded({"total_count": 101, "jobs": rows})
                last = dict(original, id=10100)
                p.data[page_two] = encoded({"total_count": 102 if change == "total" else 101,
                                           "jobs": [last] if change == "total" else [rows[0]]})
                adapter = transport.BoundedTransport(self.context, self.plan, p)
                adapter.begin()
                adapter.request_json(page_one)
                with self.assertRaises(ValueError):
                    adapter.request_json(page_two)
                self.assertEqual(p.paths, [p.run_path, page_one, page_two])
                self.assertTrue(all(s.was_closed for s in p.streams))

    def test_completed_listing_refuses_extra_or_duplicate_page_before_read(self):
        for page in (1, 2):
            with self.subTest(page=page):
                p = InertProvider(self.plan)
                adapter = transport.BoundedTransport(self.context, self.plan, p)
                adapter.begin()
                path = metadata.endpoint(self.identity, "jobs", 1)
                adapter.request_json(path)
                before = list(p.paths)
                with self.assertRaises(ValueError):
                    adapter.request_json(metadata.endpoint(self.identity, "jobs", page))
                self.assertEqual(p.paths, before)


    def test_interstitial_zip_padding_is_not_a_hidden_second_payload(self):
        value = archive(self.provider.receipts[2201])
        footer = list(struct.unpack("<4s4H2LH", value[-22:]))
        offset = footer[6]
        footer[6] += 4
        changed = value[:offset] + b"GAP!" + value[offset:-22] + struct.pack("<4s4H2LH", *footer)
        self.provider.put_archive(2201, changed)
        self.assert_rejected()

    def test_signed_and_unsigned_descriptor_zip_frames_decode_single_receipt(self):
        receipt = self.provider.receipts[2201]
        signed = archive(receipt, compression=zipfile.ZIP_DEFLATED, descriptor=True)
        footer = list(struct.unpack("<4s4H2LH", signed[-22:]))
        start = footer[6] - 16
        self.assertEqual(signed[start:start+4], b"PK\x07\x08")
        footer[6] -= 4
        unsigned = signed[:start] + signed[start+4:-22] + struct.pack("<4s4H2LH", *footer)
        for value in (signed, unsigned):
            with self.subTest(length=len(value)):
                self.assertEqual(transport.decode_receipt(value), receipt)

    def test_data_descriptor_values_must_match_central_directory(self):
        value = bytearray(archive(self.provider.receipts[2201], descriptor=True))
        footer = struct.unpack("<4s4H2LH", value[-22:])
        descriptor_start = footer[6] - 16
        self.assertEqual(value[descriptor_start:descriptor_start+4], b"PK\x07\x08")
        value[descriptor_start+4] ^= 1  # bounded inert CRC declaration only
        self.provider.put_archive(2201, bytes(value))
        self.assert_rejected()


    def test_checkout_change_during_final_snapshot_cannot_return_success(self):
        root = self.root
        class ChangingProvider(InertProvider):
            def open_read(inner, path):
                if path == inner.run_path and inner.run_reads == 1:
                    (root / "readme.txt").write_text("changed during final snapshot\n", encoding="utf-8")
                return super().open_read(path)
        p = ChangingProvider(self.plan)
        self.assert_rejected(p)
        self.assertEqual(p.run_reads, 2)


    def test_dos_directory_attribute_is_not_a_regular_receipt(self):
        value = bytearray(archive(self.provider.receipts[2201]))
        footer = struct.unpack("<4s4H2LH", value[-22:])
        struct.pack_into("<I", value, footer[6] + 38, 0x10)
        self.provider.put_archive(2201, bytes(value))
        self.assert_rejected()


if __name__ == "__main__":
    unittest.main()
