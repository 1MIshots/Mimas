"""Inert group observations through producer and bounded collector, no runner."""

import base64
import copy
from contextlib import contextmanager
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

import mutation_collect as collector
import mutation_metadata as metadata
import mutation_producer as producer
import mutation_provider as readprovider
import mutation_transport as transport

SOURCE = "CASES=[('amber',), ('blue',), ('cyan',), ('denim',)]\nraise AssertionError('never execute')\n"


class Provider:
    def __init__(self, values):
        self.values, self.calls = values, []

    def open_read(self, path):
        self.calls.append(path)
        return io.BytesIO(self.values[path])


class Produce(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="mimas-producer-")
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.root = self.folder / "checkout"
        self.root.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "inert fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.root / "panel").mkdir()
        (self.root / "panel/mutation_check.py").write_text(SOURCE)
        self.git("add", "."); self.git("commit", "-qm", "base")
        base = self.git("rev-parse", "HEAD")
        (self.root / "readme").write_text("inert head")
        self.git("add", "."); self.git("commit", "-qm", "head")
        head = self.git("rev-parse", "HEAD")
        self.identity = dict(repository="fixture/project", event="pull_request", run_id=51,
                             run_attempt=3, base_sha=base, head_sha=head, tested_sha=head,
                             tested_tree_sha=self.git("rev-parse", "HEAD^{tree}"))
        self.context = dict(event="pull_request", identity=self.identity,
                            api_head_sha="a" * 40, checkout_mode="head")
        self.planner = dict(full="false", panel="true", mutations="all", docs="true")
        self.plan = collector.prepare(self.root, self.context, self.planner, max_groups=2)["plan"]
        self.group = next(iter(self.plan["groups"]))
        self.job = 101
        self.outcome = self.observation(self.plan, self.group, self.job)

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, capture_output=True,
                              text=True, check=True, timeout=10).stdout.strip()

    def observation(self, plan, group, job):
        return dict(identity=copy.deepcopy(plan["identity"]), plan_sha256=plan["plan_sha256"],
                    group=group, job_id=job, status="completed", conclusion="success", exit_code=0,
                    results=[dict(case=name, status="success") for name in plan["groups"][group]])

    def produce(self, **kw):
        values = dict(root=self.root, context=self.context, planner=self.planner, group=self.group,
                      job_id=self.job, outcome=self.outcome, max_groups=2)
        values.update(kw)
        return producer.produce(**values)

    def test_exact_receipt_and_deterministic_raw_archive_digest(self):
        first = self.produce(); second = self.produce()
        self.assertEqual(first, second)
        artifact = first["artifact"]
        self.assertEqual(transport.decode_receipt(artifact["zip"]), artifact["receipt"])
        self.assertEqual(artifact["name"], metadata.artifact_name(self.identity, self.group))
        self.assertEqual(artifact["digest"], "sha256:" + hashlib.sha256(artifact["zip"]).hexdigest())
        self.assertEqual(first["plan"], self.plan)

    def collect(self, plan, planner, selector=None, change=None, concrete=False):
        root = "/repos/fixture/project/actions"
        api = "https://api.github.com" + root
        run_path = root + "/runs/51"
        values = {run_path: json.dumps(dict(id=51, run_attempt=3, head_sha="a" * 40,
                  event="pull_request", repository={"full_name": "fixture/project"},
                  url="https://api.github.com" + run_path)).encode()}
        jobs, artifacts = [], []
        for index, group in enumerate(plan["groups"], 1):
            job = 100 + index
            result = producer.produce(self.root, self.context, planner, group, job,
                                      self.observation(plan, group, job), selector, 2)
            artifact = result["artifact"]
            jobs.append(dict(id=job, name=metadata.job_name(group), status="completed", conclusion="success",
                             run_id=51, run_attempt=3, head_sha="a" * 40, run_url=api + "/runs/51",
                             url=api + f"/jobs/{job}"))
            artifacts.append(dict(id=200+index, name=artifact["name"], expired=False,
                                  workflow_run={"id": 51, "head_sha": "a" * 40},
                                  digest=artifact["digest"]))
            values[root + f"/artifacts/{200+index}/zip"] = artifact["zip"]
        if change:
            change(jobs, artifacts, values)
        for kind, rows in (("jobs", jobs), ("artifacts", artifacts)):
            values[metadata.endpoint(self.identity, kind, 1)] = json.dumps({"total_count": len(rows), kind: rows}).encode()
        provider = Provider(values)
        if concrete:
            class Response:
                def __init__(self, status, headers, raw):
                    self.status, self.headers, self.raw = status, headers, io.BytesIO(raw)
                def read(self, size, timeout):
                    return self.raw.read(size)
            class Sender:
                @contextmanager
                def request(sender, host, path, headers, timeout):
                    self.assertGreater(timeout, 0)
                    if host == "api.github.com":
                        self.assertEqual(headers.get("Authorization"), "Bearer synthetic_LOCAL_ONLY")
                        if path.endswith("/zip"):
                            ident = path.split("/")[-2]
                            yield Response(302, [("Location", "https://archive.example.org/object/"+ident)], b"")
                        else:
                            yield Response(200, [("Content-Type", "application/json")], values[path])
                    else:
                        self.assertEqual(host, "archive.example.org")
                        self.assertNotIn("Authorization", headers)
                        self.assertNotIn("Cookie", headers)
                        ident = path.split("/")[-1]
                        yield Response(200, [("Content-Type", "application/zip")],
                                       values[root+f"/artifacts/{ident}/zip"])
            provider = readprovider.GitHubReadProvider("fixture/project", 51, 3,
                         token="synthetic_LOCAL_ONLY", redirect_hosts=("archive.example.org",), sender=Sender())
        with mock.patch.object(socket, "create_connection", side_effect=AssertionError("no network")):
            result = transport.collect(self.root, self.context, planner, provider, selector, 2)
        return result, provider

    def test_complete_real_producer_to_collector_entrypoint(self):
        result, provider = self.collect(self.plan, self.planner)
        self.assertTrue(result["audit"]["complete"])
        self.assertEqual(result["audit"]["expected"], 4)
        self.assertEqual(len([p for p in provider.calls if p.endswith("/zip")]), 2)

    def test_complete_concrete_provider_chain_with_fake_http_sender(self):
        result, provider = self.collect(self.plan, self.planner, concrete=True)
        self.assertIsInstance(provider, readprovider.GitHubReadProvider)
        self.assertTrue(result["audit"]["complete"])
        self.assertEqual(result["audit"]["expected"], 4)

    def test_global_full_true_all_still_complete(self):
        planner = dict(self.planner, full="true")
        plan = collector.prepare(self.root, self.context, planner, max_groups=2)["plan"]
        self.assertTrue(self.collect(plan, planner)[0]["audit"]["complete"])

    def test_changed_selection_and_empty_selection_roundtrip(self):
        planner = dict(self.planner, mutations="changed")
        for chosen in (["blue", "denim"], []):
            with self.subTest(chosen=chosen):
                selector = lambda _, selected=chosen: selected
                plan = collector.prepare(self.root, self.context, planner, selector, 2)["plan"]
                result, _ = self.collect(plan, planner, selector)
                self.assertTrue(result["audit"]["complete"])
                self.assertEqual(result["audit"]["expected"], len(chosen))

    def test_changed_conservative_fallback_all_roundtrip(self):
        planner = dict(self.planner, mutations="changed")
        selector = lambda _: None
        plan = collector.prepare(self.root, self.context, planner, selector, 2)["plan"]
        self.assertEqual(plan["manifest"]["scope"], "all")
        self.assertTrue(self.collect(plan, planner, selector)[0]["audit"]["complete"])

    def test_foreign_identity_group_job_plan_and_invalid_status_fail(self):
        options = [("plan_sha256", "b" * 64), ("group", "group-002"), ("job_id", 102),
                   ("job_id", True), ("status", "queued"), ("conclusion", "cancelled"),
                   ("conclusion", None), ("exit_code", 1), ("exit_code", True)]
        for key, value in options:
            with self.subTest(key=key, value=value):
                outcome = copy.deepcopy(self.outcome); outcome[key] = value
                with self.assertRaisesRegex(ValueError, "^group observation could not produce a receipt$"):
                    self.produce(outcome=outcome)
        for key, value in (("run_attempt", 2), ("run_id", 52), ("tested_tree_sha", "b"*40)):
            outcome = copy.deepcopy(self.outcome); outcome["identity"][key] = value
            with self.assertRaises(ValueError): self.produce(outcome=outcome)

    def test_missing_duplicate_unplanned_out_of_order_or_unsuccessful_case_refused(self):
        rows = self.outcome["results"]
        variants = [[], rows[:-1], [rows[0], rows[0]], list(reversed(rows)),
                    [dict(rows[0], case="unassigned"), rows[1]],
                    [dict(rows[0], status="skipped"), rows[1]],
                    rows + [rows[-1]]]
        for result in variants:
            with self.subTest(result=result):
                outcome = dict(self.outcome, results=result)
                with self.assertRaises(ValueError): self.produce(outcome=outcome)

    def test_result_and_outcome_extra_keys_refused(self):
        for outcome in (dict(self.outcome, extra="ignored"), dict(self.outcome, results=[
                dict(self.outcome["results"][0], extra="ignored"), self.outcome["results"][1]])):
            with self.assertRaises(ValueError): self.produce(outcome=outcome)

    def test_untrusted_group_invocation_is_not_learned_from_outcome(self):
        for options in (dict(group="unplanned"), dict(group=None), dict(job_id=None), dict(job_id=True)):
            with self.assertRaises(ValueError): self.produce(**options)

    def test_input_and_archive_byte_limits(self):
        with mock.patch.object(producer, "MAX_INPUT_BYTES", 20):
            with self.assertRaises(ValueError): self.produce()
        with mock.patch.object(transport, "MAX_ZIP_BYTES", 20):
            with self.assertRaises(ValueError): self.produce()
        with mock.patch.object(producer, "MAX_RESULTS", 1):
            with self.assertRaises(ValueError): self.produce()

    def test_unrepresentable_case_label_cannot_emit_a_success_receipt(self):
        source = "CASES=[(%r,), ('blue',)]\n" % "amber\u2028split"
        (self.root / "panel/mutation_check.py").write_text(source)
        self.git("add", "."); self.git("commit", "-qm", "inert separator label")
        head = self.git("rev-parse", "HEAD")
        identity = dict(self.identity, head_sha=head, tested_sha=head,
                        tested_tree_sha=self.git("rev-parse", "HEAD^{tree}"))
        context = dict(self.context, identity=identity)
        plan = collector.prepare(self.root, context, self.planner, max_groups=1)["plan"]
        group = next(iter(plan["groups"]))
        with self.assertRaises(ValueError):
            producer.produce(self.root, context, self.planner, group, self.job,
                             self.observation(plan, group, self.job))

    def test_dirty_checkout_refused_and_selector_cannot_change_source(self):
        (self.root / "untracked").write_text("not trusted")
        with self.assertRaises(ValueError): self.produce()
        (self.root / "untracked").unlink()
        def selector(_):
            (self.root / "readme").write_text("changed")
            return ["blue"]
        with self.assertRaises(ValueError): self.produce(planner=dict(self.planner, mutations="changed"), selector=selector)

    def test_missing_sibling_failed_job_and_stale_artifact_cannot_close_a_batch(self):
        for change in (lambda jobs, artifacts, values: jobs.pop(),
                       lambda jobs, artifacts, values: jobs[0].update(conclusion="failure"),
                       lambda jobs, artifacts, values: artifacts.pop(),
                       lambda jobs, artifacts, values: artifacts[0].update(name="old-attempt"),
                       lambda jobs, artifacts, values: artifacts[1].update(name=artifacts[0]["name"])):
            with self.assertRaises(ValueError): self.collect(self.plan, self.planner, change=change)

    def test_legacy_and_skip_emit_no_receipt_and_never_plan_a_pr_identity(self):
        for event in ("push", "workflow_dispatch"):
            result = producer.produce(None, {"event": event}, dict(full="true", panel="true", mutations="all"))
            self.assertEqual(result["path"], "legacy-all")
            self.assertIsNone(result["artifact"])
        result = producer.produce(None, {"event": "pull_request"}, dict(full="false", panel="false", mutations="changed"))
        self.assertEqual(result["path"], "planned-skip"); self.assertIsNone(result["artifact"])
        with self.assertRaises(ValueError):
            producer.produce(None, {"event": "push"}, dict(full="true", panel="true", mutations="all"), outcome=self.outcome)

    def cli(self, outcome=None, extra=()):
        for name, value in (("context", self.context), ("planner", self.planner),
                            ("outcome", self.outcome if outcome is None else outcome)):
            (self.folder / (name+".json")).write_text(json.dumps(value))
        return subprocess.run([sys.executable, str(Path(producer.__file__).resolve()),
             "--checkout", str(self.root), "--context", str(self.folder / "context.json"),
             "--planner", str(self.folder / "planner.json"), "--outcome", str(self.folder / "outcome.json"),
             "--group", self.group, "--job-id", str(self.job), "--max-groups", "2", *extra],
             text=True, capture_output=True, timeout=15)

    def test_cli_prints_bounded_archive_and_digest(self):
        result = self.cli(); self.assertEqual(result.returncode, 0, result.stderr)
        value = json.loads(result.stdout)
        raw = base64.b64decode(value["artifact"]["zip_base64"], validate=True)
        self.assertEqual(transport.decode_receipt(raw), value["artifact"]["receipt"])
        self.assertEqual("sha256:" + hashlib.sha256(raw).hexdigest(), value["artifact"]["digest"])

    def test_cli_failure_has_no_partial_artifact_or_untrusted_error(self):
        result = self.cli(dict(self.outcome, conclusion="sensitive-invalid-service-message"))
        self.assertEqual(result.returncode, 2); self.assertEqual(result.stdout, "")
        self.assertEqual(result.stderr, "group producer: invalid input\n")


if __name__ == "__main__":
    unittest.main()
