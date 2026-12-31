"""Independent inert producer-to-byte-collector roundtrip and refusal cases.

Only tiny committed source fixtures are parsed as data. No runner source is
imported, no mutation case, Go, database, network or live Actions is executed.
"""

import base64
import copy
import hashlib
import io
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

import mutation_collect as collector
import mutation_metadata as metadata
import mutation_producer as producer
import mutation_transport as transport

SOURCE = "CASES = [('ordinary amber',), ('ordinary blue',), ('ordinary cyan',), ('ordinary dune',)]\nraise AssertionError('data only, never executed')\n"
API_SHA = "9" * 40


def encoded(value):
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode()


class WireProvider:
    """Independent API-shaped byte fixture populated only from produced blobs."""
    def __init__(self, plan, artifacts):
        identity = plan["identity"]
        self.identity = copy.deepcopy(identity)
        self.root = f"/repos/{identity['repository']}/actions"
        self.run_path = self.root + f"/runs/{identity['run_id']}"
        self.run = {"id": identity["run_id"], "run_attempt": identity["run_attempt"],
                    "head_sha": API_SHA, "event": "pull_request",
                    "repository": {"full_name": identity["repository"]},
                    "url": "https://api.github.com" + self.run_path}
        self.final_run = None
        self.run_reads = 0
        self.paths, self.streams = [], []
        self.jobs, self.artifacts, self.data = [], [], {}
        for number, (group, blob) in enumerate(artifacts.items(), 1):
            jobid = blob["receipt"]["job_id"]
            artifactid = 21000 + number
            self.jobs.append({"id": jobid, "run_id": identity["run_id"],
                              "run_attempt": identity["run_attempt"], "head_sha": API_SHA,
                              "run_url": "https://api.github.com" + self.run_path,
                              "url": f"https://api.github.com{self.root}/jobs/{jobid}",
                              "name": metadata.job_name(group),
                              "status": "completed", "conclusion": "success"})
            self.artifacts.append({"id": artifactid, "name": blob["name"],
                                   "digest": blob["digest"], "expired": False,
                                   "workflow_run": {"id": identity["run_id"], "head_sha": API_SHA}})
            self.data[self.zip_path(artifactid)] = blob["zip"]
        self.refresh()

    def zip_path(self, ident):
        return self.root + f"/artifacts/{ident}/zip"

    def refresh(self):
        for kind in ("jobs", "artifacts"):
            items = getattr(self, kind)
            self.data[metadata.endpoint(self.identity, kind, 1)] = encoded(
                {"total_count": len(items), kind: items})

    def open_read(self, path):
        self.paths.append(path)
        if path == self.run_path:
            self.run_reads += 1
            value = self.run if self.run_reads == 1 or self.final_run is None else self.final_run
            raw = encoded(value)
        else:
            if path not in self.data:
                raise AssertionError("unexpected independent byte path")
            raw = self.data[path]
        stream = io.BytesIO(raw)
        self.streams.append(stream)
        return stream


class ProducerIndependent(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="mimas-producer-independent-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "inert fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.root / "panel").mkdir()
        (self.root / "panel/mutation_check.py").write_text(SOURCE)
        self.git("add", ".")
        self.git("commit", "-qm", "independent inert base")
        base = self.git("rev-parse", "HEAD").strip()
        (self.root / "readme.txt").write_text("independent head\n")
        self.git("add", ".")
        self.git("commit", "-qm", "independent inert head")
        head = self.git("rev-parse", "HEAD").strip()
        self.identity = {"repository": "inert/roundtrip", "event": "pull_request",
                         "base_sha": base, "head_sha": head, "tested_sha": head,
                         "tested_tree_sha": self.git("rev-parse", "HEAD^{tree}").strip(),
                         "run_id": 49171, "run_attempt": 3}
        self.context = {"event": "pull_request", "identity": self.identity,
                        "api_head_sha": API_SHA, "checkout_mode": "head"}
        self.planner = {"full": "false", "panel": "true", "mutations": "all", "ui": "false"}
        self.selector = None
        self.plan = self.prepare()["plan"]

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.root), *args], check=True,
                              capture_output=True, text=True, timeout=10).stdout

    def prepare(self):
        return collector.prepare(self.root, self.context, self.planner,
                                 selector=self.selector, max_groups=2)

    def outcome(self, group=None, jobid=11001):
        group = group or next(iter(self.plan["groups"]))
        return {"identity": copy.deepcopy(self.identity), "plan_sha256": self.plan["plan_sha256"],
                "group": group, "job_id": jobid, "status": "completed", "conclusion": "success",
                "exit_code": 0, "results": [{"case": name, "status": "success"}
                                            for name in self.plan["groups"][group]]}

    def invoke(self, outcome=None, group=None, jobid=11001, **options):
        group = group or next(iter(self.plan["groups"]))
        return producer.produce(self.root, self.context, self.planner, group=group, job_id=jobid,
                                outcome=self.outcome(group, jobid) if outcome is None else outcome,
                                selector=self.selector, max_groups=2, **options)

    def blobs(self):
        return {group: self.invoke(group=group, jobid=11001 + i)["artifact"]
                for i, group in enumerate(self.plan["groups"])}

    def collect(self, wire):
        with mock.patch.object(socket, "create_connection", side_effect=AssertionError("no network")):
            return transport.collect(self.root, self.context, self.planner, wire,
                                     selector=self.selector, max_groups=2)

    def assert_rejected(self, wire):
        try:
            value = self.collect(wire)
        except (ValueError, KeyError, TypeError, OSError):
            return
        self.assertIs(value.get("audit", {}).get("complete"), False, value)

    def cli(self, *, context_raw=None, outcome_raw=None):
        with tempfile.TemporaryDirectory(prefix="mimas-producer-cli-independent-") as temporary:
            config = Path(temporary)
            (config / "context.json").write_bytes(encoded(self.context) if context_raw is None else context_raw)
            (config / "planner.json").write_bytes(encoded(self.planner))
            (config / "outcome.json").write_bytes(encoded(self.outcome()) if outcome_raw is None else outcome_raw)
            return subprocess.run([sys.executable, str(Path(producer.__file__).resolve()),
                "--checkout", str(self.root), "--context", str(config / "context.json"),
                "--planner", str(config / "planner.json"), "--group", "group-001",
                "--job-id", "11001", "--outcome", str(config / "outcome.json"),
                "--max-groups", "2"], capture_output=True, text=True, timeout=15)

    def test_cli_envelope_roundtrips_exact_produced_binary_without_writing_checkout(self):
        value = self.cli()
        self.assertEqual(value.returncode, 0, value.stderr)
        result = json.loads(value.stdout)
        self.assertEqual(result["path"], "grouped-pr")
        self.assertEqual(result["artifact"]["receipt"], self.invoke()["artifact"]["receipt"])
        raw = base64.b64decode(result["artifact"]["zip_base64"], validate=True)
        self.assertEqual(raw, self.invoke()["artifact"]["zip"])
        self.assertEqual(result["artifact"]["digest"], "sha256:" + hashlib.sha256(raw).hexdigest())
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(value.stderr, "")

    def test_cli_duplicate_keys_and_invalid_or_large_file_do_not_emit_artifact(self):
        outcome = encoded(self.outcome())
        duplicate = outcome.replace(b'"exit_code":0', b'"exit_code":0,"exit_code":0')
        self.assertNotEqual(outcome, duplicate)
        for raw in (duplicate, b'{"canary":"never-echo"}', b'[]', b'null',
                    b'{"canary":NaN}', b'\xff', b'x' * (producer.MAX_INPUT_BYTES + 1)):
            with self.subTest(kind=raw[:32]):
                value = self.cli(outcome_raw=raw)
                self.assertEqual(value.returncode, 2)
                self.assertEqual(value.stdout, "")
                self.assertEqual(value.stderr, "group producer: invalid input\n")

    def test_api_oversized_input_is_refused_before_checkout_planning(self):
        context = dict(self.context, unexpected="x" * (producer.MAX_INPUT_BYTES + 1))
        with mock.patch.object(collector, "prepare") as prepare:
            with self.assertRaises(ValueError):
                producer.produce(self.root, context, self.planner)
            prepare.assert_not_called()

    def test_dirty_source_checkout_does_not_produce_any_receipt(self):
        (self.root / "readme.txt").write_text("dirty change\n")
        with self.assertRaises(ValueError):
            self.invoke()

    def test_exact_producer_bytes_roundtrip_through_real_collector(self):
        blobs = self.blobs()
        wire = WireProvider(self.plan, blobs)
        result = self.collect(wire)
        self.assertTrue(result["audit"]["complete"], result)
        self.assertEqual((result["audit"]["groups"], result["audit"]["expected"]), (2, 4))
        self.assertEqual(wire.run_reads, 2)
        self.assertTrue(all(stream.closed for stream in wire.streams))
        self.assertEqual({wire.zip_path(item["id"]) for item in wire.artifacts},
                         {path for path in wire.paths if path.endswith("/zip")})
        self.assertEqual(len({blob["name"] for blob in blobs.values()}), 2)
        self.assertFalse(any(path.startswith("https:") for path in wire.paths))

    def test_new_attempt_has_distinct_names_and_receipts(self):
        previous = self.blobs()
        self.identity["run_attempt"] = 4
        self.plan = self.prepare()["plan"]
        current = self.blobs()
        for group in current:
            self.assertNotEqual(previous[group]["name"], current[group]["name"])
            self.assertNotEqual(previous[group]["digest"], current[group]["digest"])
            self.assertEqual(current[group]["receipt"]["identity"]["run_attempt"], 4)
        result = self.collect(WireProvider(self.plan, current))
        self.assertTrue(result["audit"]["complete"], result)

    def test_artifact_single_regular_member_digest_and_deterministic_bytes(self):
        first = self.invoke()["artifact"]
        second = self.invoke()["artifact"]
        self.assertEqual(first, second)
        self.assertEqual(first["name"], metadata.artifact_name(self.identity, next(iter(self.plan["groups"]))))
        self.assertEqual(first["digest"], "sha256:" + hashlib.sha256(first["zip"]).hexdigest())
        with zipfile.ZipFile(io.BytesIO(first["zip"])) as z:
            self.assertEqual(z.namelist(), ["receipt.json"])
            self.assertEqual(json.loads(z.read("receipt.json")), first["receipt"])

    def test_all_mode_is_not_narrowed_by_global_full(self):
        for full in ("true", "false"):
            with self.subTest(full=full):
                self.planner["full"] = full
                self.plan = self.prepare()["plan"]
                result = self.collect(WireProvider(self.plan, self.blobs()))
                self.assertTrue(result["audit"]["complete"], result)
                self.assertEqual(result["audit"]["expected"], 4)

    def test_changed_selection_keeps_source_order_and_exact_subset(self):
        self.planner["mutations"] = "changed"
        self.selector = lambda _: ["ordinary dune", "ordinary blue"]
        self.plan = self.prepare()["plan"]
        result = self.collect(WireProvider(self.plan, self.blobs()))
        self.assertTrue(result["audit"]["complete"], result)
        self.assertEqual(result["plan"]["manifest"]["cases"], ["ordinary blue", "ordinary dune"])
        self.assertEqual(result["audit"]["expected"], 2)

    def test_empty_changed_selection_produces_required_zero_case_receipt(self):
        self.planner["mutations"] = "changed"
        self.selector = lambda _: []
        self.plan = self.prepare()["plan"]
        wire = WireProvider(self.plan, self.blobs())
        result = self.collect(wire)
        self.assertTrue(result["audit"]["complete"], result)
        self.assertEqual((result["audit"]["groups"], result["audit"]["expected"]), (1, 0))
        self.assertTrue(any(path.endswith("/zip") for path in wire.paths))

    def test_no_success_receipt_for_missing_duplicate_or_unplanned_case(self):
        for mode in ("missing", "duplicate", "foreign", "reordered"):
            outcome = self.outcome()
            if mode == "missing":outcome["results"].pop()
            if mode == "duplicate":outcome["results"][1] = copy.deepcopy(outcome["results"][0])
            if mode == "foreign":outcome["results"][1]["case"] = "ordinary foreign"
            if mode == "reordered":outcome["results"].reverse()
            with self.subTest(mode=mode), self.assertRaises((ValueError, TypeError, KeyError)):
                self.invoke(outcome)

    def test_no_success_receipt_for_unsuccessful_or_incomplete_outcome(self):
        for key, bad in (("status", "in_progress"), ("status", "queued"),
                         ("conclusion", "failure"), ("conclusion", "cancelled"),
                         ("conclusion", "skipped"), ("exit_code", 1), ("exit_code", -9),
                         ("exit_code", True), ("exit_code", "0")):
            outcome = self.outcome();outcome[key] = bad
            with self.subTest(key=key, bad=bad), self.assertRaises((ValueError, TypeError, KeyError)):
                self.invoke(outcome)
        for bad in ("failure", "skipped", "pending", "SUCCESS", None):
            outcome = self.outcome();outcome["results"][0]["status"] = bad
            with self.subTest(case_status=bad), self.assertRaises((ValueError, TypeError, KeyError)):
                self.invoke(outcome)

    def test_untrusted_outcome_cannot_supply_a_different_identity_or_plan(self):
        mutations = (("run_attempt", 2), ("run_id", 49170), ("head_sha", "1" * 40),
                     ("base_sha", "2" * 40), ("tested_tree_sha", "3" * 40),
                     ("repository", "other/project"), ("event", "push"))
        for key, value in mutations:
            outcome = self.outcome();outcome["identity"][key] = value
            with self.subTest(field=key), self.assertRaises((ValueError, TypeError, KeyError)):
                self.invoke(outcome)
        outcome = self.outcome();outcome["plan_sha256"] = "0" * 64
        with self.assertRaises((ValueError, TypeError, KeyError)):self.invoke(outcome)

    def test_bool_and_mismatched_job_or_group_cannot_bind(self):
        for field, value in (("job_id", True), ("job_id", 11002),
                             ("group", "group-002"), ("group", "not-planned")):
            outcome = self.outcome();outcome[field] = value
            with self.subTest(field=field, value=value), self.assertRaises((ValueError, TypeError, KeyError)):
                self.invoke(outcome)
        with self.assertRaises((ValueError, TypeError, KeyError)):
            self.invoke(jobid=True)

    def test_unknown_outcome_and_result_fields_do_not_bypass_strict_shape(self):
        outcome = self.outcome();outcome["success"] = True
        with self.assertRaises((ValueError, TypeError, KeyError)):self.invoke(outcome)
        outcome = self.outcome();outcome["results"][0]["extra"] = True
        with self.assertRaises((ValueError, TypeError, KeyError)):self.invoke(outcome)

    def test_output_is_detached_from_caller_outcome(self):
        outcome = self.outcome(); value = self.invoke(outcome)
        before = copy.deepcopy(value)
        outcome["identity"]["repository"] = "changed/project"
        outcome["results"][0]["case"] = "changed case"
        self.assertEqual(value, before)

    def test_missing_current_group_never_closes_partial_collection(self):
        wire = WireProvider(self.plan, self.blobs())
        wire.artifacts.pop();wire.refresh()
        self.assert_rejected(wire)
        self.assertFalse(any(path.endswith("/zip") for path in wire.paths))

    def test_one_artifact_name_cannot_close_two_groups(self):
        wire = WireProvider(self.plan, self.blobs())
        wire.artifacts[1]["name"] = wire.artifacts[0]["name"];wire.refresh()
        self.assert_rejected(wire)
        self.assertFalse(any(path.endswith("/zip") for path in wire.paths))

    def test_prior_attempt_artifact_cannot_replace_current_sibling(self):
        wire = WireProvider(self.plan, self.blobs())
        old_identity = dict(self.identity, run_attempt=2)
        wire.artifacts[1]["name"] = metadata.artifact_name(old_identity, "group-002")
        wire.refresh();self.assert_rejected(wire)

    def test_produced_receipt_never_overrides_failed_current_job(self):
        wire = WireProvider(self.plan, self.blobs())
        wire.jobs[1]["conclusion"] = "failure";wire.refresh()
        self.assert_rejected(wire)
        self.assertFalse(any(path.endswith("/zip") for path in wire.paths))

    def test_same_valid_receipt_different_zip_rejected_before_decode(self):
        # The digest belongs to independently obtained selected metadata, not
        # to a value recomputed from the candidate download by the collector.
        wire = WireProvider(self.plan, self.blobs())
        ident = wire.artifacts[0]["id"]
        original = wire.data[wire.zip_path(ident)]
        with zipfile.ZipFile(io.BytesIO(original)) as z:
            same_receipt = z.read("receipt.json")
        altered = io.BytesIO()
        with zipfile.ZipFile(altered, "w", compression=zipfile.ZIP_DEFLATED) as z:
            info = zipfile.ZipInfo("receipt.json", date_time=(2025, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, same_receipt)
        changed = altered.getvalue()
        self.assertNotEqual(original, changed)
        self.assertEqual(json.loads(same_receipt), next(iter(self.blobs().values()))["receipt"])
        # Both ZIPs are valid to the unchanged archive/receipt decoder. Only
        # the independently selected raw-byte digest distinguishes this wire.
        decoded, _ = transport._decode_receipt(changed, transport.MAX_RECEIPT_BYTES)
        self.assertEqual(decoded, json.loads(same_receipt))
        wire.data[wire.zip_path(ident)] = changed
        with mock.patch.object(transport, "_decode_receipt", side_effect=AssertionError("must reject before decode")) as decode:
            with self.assertRaises(ValueError):self.collect(wire)
            decode.assert_not_called()

    def test_current_attempt_change_after_last_download_refuses_success(self):
        wire = WireProvider(self.plan, self.blobs())
        wire.final_run = dict(wire.run, run_attempt=4)
        self.assert_rejected(wire)
        self.assertEqual(wire.run_reads, 2)

    def test_checkout_change_between_plan_and_collection_is_not_success(self):
        wire = WireProvider(self.plan, self.blobs())
        original = wire.open_read
        def changed(path):
            stream = original(path)
            if path == wire.run_path and wire.run_reads == 2:
                (self.root / "changed.txt").write_text("late checkout change\n")
            return stream
        wire.open_read = changed
        self.assert_rejected(wire)

    def test_non_pr_full_path_preserved_without_artifact_or_checkout_access(self):
        for event in ("push", "workflow_dispatch"):
            with self.subTest(event=event):
                result = producer.produce("/nonexistent/unread", {"event": event},
                    dict(self.planner, full="true"))
                self.assertEqual(result["path"], "legacy-all")
                self.assertIsNone(result["plan"])
                self.assertIsNone(result["artifact"])
                self.assertNotIn("complete", result)
                with self.assertRaises((ValueError, TypeError, KeyError)):
                    producer.produce("/nonexistent/unread", {"event": event},
                                     dict(self.planner, full="true"), outcome=self.outcome())

    def test_planned_skip_preserves_other_job_outputs_but_makes_no_success(self):
        planner = dict(self.planner, panel="false", mutations="changed", docs="true")
        value = producer.produce("/nonexistent/unread", {"event": "pull_request"}, planner)
        self.assertEqual(value["path"], "planned-skip")
        self.assertEqual(value["planner"], planner)
        self.assertIsNone(value["artifact"])
        self.assertNotIn("complete", value)


if __name__ == "__main__":
    unittest.main()
