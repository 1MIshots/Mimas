"""Independent inert checkout/collector integration acceptance scenarios.

Git commands only build disposable local repositories. No case is executed,
no Go or network operation is requested, and no workflow is changed.
"""

import copy
import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import mutation_collect as collect
import mutation_metadata as metadata
import mutation_partition as partition

SOURCE = "CASES = [('fixture amber',), ('fixture blue',), ('fixture cyan',), ('fixture dove',)]\nraise AssertionError('source must never be executed')\n"
PLANNER = {"full": "false", "panel": "true", "mutations": "all", "docs": "true", "ui": "false"}
API_SHA = "9" * 40


class Transport:
    def __init__(self, plan):
        identity = plan["identity"]
        self.identity = identity
        self.paths, self.downloads = [], []
        root = f"https://api.github.com/repos/{identity['repository']}/actions"
        self.jobs, self.artifacts, self.receipts = [], [], {}
        for i, (group, names) in enumerate(plan["groups"].items(), 1):
            jobid, artifactid = 100 + i, 200 + i
            self.jobs.append({"id": jobid, "run_id": identity["run_id"], "head_sha": API_SHA,
                              "run_url": root + f"/runs/{identity['run_id']}",
                              "url": root + f"/jobs/{jobid}",
                              "name": "mimas-panel-group-" + group,
                              "status": "completed", "conclusion": "success"})
            self.artifacts.append({"id": artifactid, "name": metadata.artifact_name(identity, group),
                                   "expired": False,
                                   "workflow_run": {"id": identity["run_id"], "head_sha": API_SHA}})
            self.receipts[artifactid] = {"version": 1, "plan_sha256": plan["plan_sha256"],
                                        "identity": copy.deepcopy(identity), "group": group,
                                        "job_id": jobid,
                                        "log": "\n".join([*("CAUGHT " + name for name in names),
                                                            f"{len(names)}/{len(names)} panel mutations caught"])}

    def request_json(self, path):
        self.paths.append(path)
        for kind in ("jobs", "artifacts"):
            records = getattr(self, kind)
            count = max(1, (len(records) + 99) // 100)
            for i in range(count):
                if path == metadata.endpoint(self.identity, kind, i + 1):
                    return {"total_count": len(records), kind: copy.deepcopy(records[100 * i:100 * (i + 1)])}
        raise AssertionError("collector requested a foreign or extra endpoint")

    def download_receipt(self, ident):
        self.downloads.append(ident)
        return copy.deepcopy(self.receipts[ident])


class IndependentCollect(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="mimas-collect-independent-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "inert fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        (self.root / "panel").mkdir()
        (self.root / "panel/mutation_check.py").write_text(SOURCE, encoding="utf-8")
        (self.root / ".gitignore").write_text("*.ignored\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "base fixture")
        self.base = self.git("rev-parse", "HEAD").strip()
        (self.root / "readme.txt").write_text("independent head fixture\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "head fixture")
        head = self.git("rev-parse", "HEAD").strip()
        self.identity = {"repository": "fixture/project", "event": "pull_request",
                         "base_sha": self.base, "head_sha": head, "tested_sha": head,
                         "tested_tree_sha": self.git("rev-parse", "HEAD^{tree}").strip(),
                         "run_id": 4321, "run_attempt": 3}

    def git(self, *args):
        p = subprocess.run(["git", "-C", str(self.root), *args], check=True,
                           text=True, capture_output=True, timeout=10)
        return p.stdout

    def plan(self, planner=None, chosen=None):
        p = copy.deepcopy(PLANNER if planner is None else planner)
        manifest = partition.expected_manifest(SOURCE, chosen)
        return partition.build_plan(manifest, copy.deepcopy(manifest), p, self.identity, 2)

    def run_collect(self, planner=None, transport=None, **extra):
        planner = copy.deepcopy(PLANNER if planner is None else planner)
        if transport is None:
            transport = Transport(self.plan(planner))
        args = dict(identity=copy.deepcopy(self.identity), api_head_sha=API_SHA,
                    checkout_mode="head", max_groups=2)
        args.update(extra)
        context = dict(event="pull_request", identity=args.pop("identity"), api_head_sha=args.pop("api_head_sha"), checkout_mode=args.pop("checkout_mode"))
        result = collect.collect(self.root, context, planner, transport, **args)
        return result["audit"], transport

    def reject(self, **kwargs):
        try:
            result, _ = self.run_collect(**kwargs)
        except (ValueError, KeyError, TypeError, OSError):
            return
        self.assertIs(result.get("complete"), False, result)

    def test_complete_real_checkout_collects_separate_ids_without_network(self):
        with mock.patch.object(socket, "create_connection", side_effect=AssertionError("no network")):
            result, transport = self.run_collect()
        self.assertTrue(result["complete"], result)
        self.assertEqual(transport.downloads, [201, 202])
        self.assertEqual(transport.paths, [metadata.endpoint(self.identity, "jobs", 1),
                                           metadata.endpoint(self.identity, "artifacts", 1)])

    def test_both_global_full_modes_keep_full_manifest_and_never_call_selector(self):
        for full in ("true", "false"):
            with self.subTest(full=full):
                p = dict(PLANNER, full=full)
                result, _ = self.run_collect(planner=p, selector=lambda _: self.fail("all called selector"))
                self.assertTrue(result["complete"], result)

    def test_changed_selection_is_derived_by_callback_from_verified_snapshot(self):
        chosen = ["fixture dove", "fixture blue"]
        p = dict(PLANNER, mutations="changed")
        seen = []
        def selector(snapshot):
            seen.append(snapshot)
            self.assertEqual(snapshot.root, self.root.resolve())
            self.assertEqual(snapshot.source, SOURCE)
            for field in ("head_sha", "base_sha", "tested_sha", "tested_tree_sha"):
                self.assertEqual(getattr(snapshot, field), self.identity[field])
            return chosen
        result, _ = self.run_collect(planner=p, transport=Transport(self.plan(p, chosen)), selector=selector)
        self.assertTrue(result["complete"], result)
        self.assertEqual(len(seen), 1)

    def test_changed_requires_explicit_selector_and_can_fall_back_to_all(self):
        p = dict(PLANNER, mutations="changed")
        self.reject(planner=p)
        result, _ = self.run_collect(planner=p, selector=lambda _: None)
        self.assertTrue(result["complete"], result)

    def test_empty_changed_still_collects_completed_empty_group(self):
        p = dict(PLANNER, mutations="changed")
        result, transport = self.run_collect(planner=p, transport=Transport(self.plan(p, [])), selector=lambda _: [])
        self.assertTrue(result["complete"], result)
        self.assertEqual(transport.downloads, [201])

    def test_checkout_identity_mismatch_fails_before_network_or_artifact(self):
        for key in ("head_sha", "tested_sha", "tested_tree_sha", "base_sha"):
            with self.subTest(key=key):
                t = Transport(self.plan())
                self.reject(transport=t, identity=dict(self.identity, **{key: "a" * 40}))
                self.assertEqual((t.paths, t.downloads), ([], []))

    def test_dirty_tracked_source_or_untracked_file_fails_before_collect(self):
        for path in ("panel/mutation_check.py", "untracked.txt"):
            with self.subTest(path=path):
                p = self.root / path
                before = p.read_text() if p.exists() else None
                p.write_text("untrusted local content\n", encoding="utf-8")
                t = Transport(self.plan())
                self.reject(transport=t)
                self.assertEqual((t.paths, t.downloads), ([], []))
                if before is None:
                    p.unlink()
                else:
                    p.write_text(before, encoding="utf-8")

    def test_no_candidate_plan_can_narrow_committed_source(self):
        # The collector must derive its own expected plan, not let a complete
        # set of internally consistent artifact claims select a smaller one.
        t = Transport(self.plan(dict(PLANNER, mutations="changed"), ["fixture amber"]))
        self.reject(transport=t)

    def test_wrong_attempt_or_tested_tree_in_receipt_cannot_self_assert_provenance(self):
        for field, value in (("run_attempt", 2), ("tested_tree_sha", "e" * 40)):
            with self.subTest(field=field):
                t = Transport(self.plan())
                for receipt in t.receipts.values():
                    receipt["identity"][field] = value
                self.reject(transport=t)

    def test_duplicate_or_foreign_jobs_rejected_without_downloads(self):
        for kind in ("duplicate", "foreign", "cancelled"):
            with self.subTest(kind=kind):
                t = Transport(self.plan())
                if kind == "duplicate":
                    t.jobs.append(copy.deepcopy(t.jobs[0]))
                elif kind == "foreign":
                    t.jobs[0]["run_id"] = 999
                else:
                    t.jobs[0]["conclusion"] = "cancelled"
                self.reject(transport=t)
                self.assertEqual(t.downloads, [])

    def test_expired_or_duplicated_current_artifacts_rejected_before_download(self):
        for kind in ("expired", "duplicate", "foreign-head"):
            with self.subTest(kind=kind):
                t = Transport(self.plan())
                if kind == "expired":
                    t.artifacts[0]["expired"] = True
                elif kind == "duplicate":
                    t.artifacts.append(dict(t.artifacts[0], id=999))
                else:
                    t.artifacts[0]["workflow_run"]["head_sha"] = "8" * 40
                self.reject(transport=t)
                self.assertEqual(t.downloads, [])

    def test_old_artifact_is_not_downloaded_and_cannot_fill_current_gap(self):
        t = Transport(self.plan())
        old = copy.deepcopy(t.artifacts[0])
        old.update(id=999, name=old["name"].replace("-3-", "-2-"))
        t.artifacts.insert(0, old)
        result, t = self.run_collect(transport=t)
        self.assertTrue(result["complete"], result)
        self.assertNotIn(999, t.downloads)
        t = Transport(self.plan())
        t.artifacts[0] = old
        self.reject(transport=t)
        self.assertEqual(t.downloads, [])

    def test_matrix_last_writer_payload_cannot_close_two_groups(self):
        t = Transport(self.plan())
        t.receipts[201] = copy.deepcopy(t.receipts[202])
        self.reject(transport=t)

    def test_api_sha_remains_independent_from_tested_checkout(self):
        # Successful case deliberately uses API_SHA different from all actual
        # git commit/tree values; do not assume merge-vs-head API semantics.
        self.assertNotIn(API_SHA, self.identity.values())
        result, _ = self.run_collect()
        self.assertTrue(result["complete"], result)
        self.reject(api_head_sha=self.identity["tested_sha"])

    def test_complete_two_page_collection_uses_last_record_and_current_attempt(self):
        t = Transport(self.plan())
        root = "https://api.github.com/repos/fixture/project/actions"
        for i in range(99):
            t.jobs.insert(0, {"id": 1000 + i, "run_id": 4321, "head_sha": API_SHA,
                              "run_url": root + "/runs/4321", "url": root + f"/jobs/{1000+i}",
                              "name": "unrelated-" + str(i), "status": "completed", "conclusion": "skipped"})
            t.artifacts.insert(0, {"id": 2000 + i, "name": "unrelated-" + str(i)})
        result, t = self.run_collect(transport=t)
        self.assertTrue(result["complete"], result)
        self.assertEqual(t.paths, [metadata.endpoint(self.identity, "jobs", 1), metadata.endpoint(self.identity, "jobs", 2),
                                  metadata.endpoint(self.identity, "artifacts", 1), metadata.endpoint(self.identity, "artifacts", 2)])

    def test_transport_failure_cannot_report_success(self):
        t = Transport(self.plan())
        t.request_json = mock.Mock(side_effect=OSError("synthetic service failure"))
        self.reject(transport=t)
        self.assertEqual(t.downloads, [])

    def test_source_change_after_snapshot_is_not_accepted(self):
        t = Transport(self.plan())
        original = t.download_receipt
        def changed(ident):
            result = original(ident)
            (self.root / "panel/mutation_check.py").write_text("different source\n", encoding="utf-8")
            return result
        t.download_receipt = changed
        self.reject(transport=t)

    def merge_fixture(self, parents=None):
        head = self.identity["head_sha"]
        tree = self.identity["tested_tree_sha"]
        if parents is None:
            parents = [self.base, head]
        argv = ["commit-tree", tree, "-m", "inert merge fixture"]
        for parent in parents:
            argv += ["-p", parent]
        tested = self.git(*argv).strip()
        self.git("checkout", "-q", "--detach", tested)
        self.identity.update(tested_sha=tested)
        return tested

    def test_selector_unknown_duplicates_and_mutating_checkout_fail_before_collect(self):
        p = dict(PLANNER, mutations="changed")
        for chosen in (["unknown inert name"], ["fixture blue", "fixture blue"], "fixture blue"):
            with self.subTest(chosen=chosen):
                t = Transport(self.plan(p))
                self.reject(planner=p, transport=t, selector=lambda _: chosen)
                self.assertEqual((t.paths, t.downloads), ([], []))
        def changed(snapshot):
            (snapshot.root / "readme.txt").write_text("selector mutation\n", encoding="utf-8")
            return ["fixture blue"]
        t = Transport(self.plan(p))
        self.reject(planner=p, transport=t, selector=changed)
        self.assertEqual((t.paths, t.downloads), ([], []))

    def test_fixed_source_must_be_regular_committed_file_not_symlink(self):
        source = self.root / "panel/mutation_check.py"
        source.unlink()
        (self.root / "fixture-source.txt").write_text(SOURCE, encoding="utf-8")
        source.symlink_to("../fixture-source.txt")
        self.git("add", ".")
        self.git("commit", "-qm", "symlink fixture")
        self.identity.update(head_sha=self.git("rev-parse", "HEAD").strip(),
                             tested_sha=self.git("rev-parse", "HEAD").strip(),
                             tested_tree_sha=self.git("rev-parse", "HEAD^{tree}").strip())
        t = Transport(self.plan())
        self.reject(transport=t)
        self.assertEqual((t.paths, t.downloads), ([], []))

    def test_nested_directory_is_not_accepted_as_verified_git_root(self):
        t = Transport(self.plan())
        context = {"event": "pull_request", "identity": self.identity,
                   "api_head_sha": API_SHA, "checkout_mode": "head"}
        with self.assertRaises(ValueError):
            collect.collect(self.root / "panel", context, PLANNER, t, max_groups=2)
        self.assertEqual((t.paths, t.downloads), ([], []))

    def test_exact_native_merge_parents_are_required_and_valid_merge_passes(self):
        self.merge_fixture()
        result, _ = self.run_collect(checkout_mode="merge")
        self.assertTrue(result["complete"], result)
        self.reject(checkout_mode="head")

    def test_reverse_missing_and_extra_native_merge_parents_are_rejected(self):
        for parents in ([self.identity["head_sha"], self.base], [self.identity["head_sha"]], []):
            with self.subTest(parents=parents):
                self.merge_fixture(parents)
                t = Transport(self.plan())
                self.reject(transport=t, checkout_mode="merge")
                self.assertEqual((t.paths, t.downloads), ([], []))

    def test_local_graft_cannot_relabel_parentless_commit_as_exact_merge(self):
        tested = self.merge_fixture([])
        # Git presentation/ancestry commands historically honored info/grafts
        # even with NO_REPLACE_OBJECTS; native commit object has no parents.
        (self.root / ".git/info/grafts").write_text(
            tested + " " + self.base + " " + self.identity["head_sha"] + "\n", encoding="utf-8")
        t = Transport(self.plan())
        self.reject(transport=t, checkout_mode="merge")
        self.assertEqual((t.paths, t.downloads), ([], []))

    def test_unrelated_native_base_is_not_ancestral_even_if_grafted(self):
        orphan = self.git("commit-tree", self.identity["tested_tree_sha"], "-m", "unrelated fixture").strip()
        self.identity["base_sha"] = orphan
        self.reject()
        (self.root / ".git/info/grafts").write_text(
            self.identity["head_sha"] + " " + orphan + "\n", encoding="utf-8")
        self.reject()

    def test_duplicate_truncated_and_changed_total_pages_fail_before_download(self):
        for kind in ("duplicate", "truncated", "invalid-total"):
            with self.subTest(kind=kind):
                t = Transport(self.plan())
                original = t.request_json
                def bad(path):
                    value = original(path)
                    if "/jobs?" in path:
                        if kind == "duplicate":
                            value["jobs"][1] = copy.deepcopy(value["jobs"][0])
                        elif kind == "truncated":
                            value["jobs"].pop()
                        else:
                            value["total_count"] = 10001
                    return value
                t.request_json = bad
                self.reject(transport=t)
                self.assertEqual(t.downloads, [])

    def test_malformed_and_foreign_receipt_cannot_be_aggregate_success(self):
        for replacement in ({"receipt": "last matrix output"}, {"identity": self.identity}):
            with self.subTest(replacement=replacement):
                t = Transport(self.plan())
                t.receipts[201] = copy.deepcopy(replacement)
                self.reject(transport=t)
        t = Transport(self.plan())
        t.receipts[201]["log"] = "CAUGHT fixture amber"
        self.reject(transport=t)

    def test_poisoned_git_environment_does_not_redirect_verified_checkout(self):
        with mock.patch.dict("os.environ", {"GIT_DIR": "/does-not-exist/fixture",
                                            "GIT_WORK_TREE": "/does-not-exist/fixture"}):
            result, _ = self.run_collect()
        self.assertTrue(result["complete"], result)

    def test_cli_plan_and_audit_use_clean_checkout_and_inert_transcript(self):
        with tempfile.TemporaryDirectory(prefix="mimas-collect-cli-fixture-") as temp:
            files = Path(temp)
            context = {"event": "pull_request", "identity": self.identity,
                       "api_head_sha": API_SHA, "checkout_mode": "head"}
            t = Transport(self.plan())
            transcript = {"responses": {
                metadata.endpoint(self.identity, "jobs", 1): {"total_count": len(t.jobs), "jobs": t.jobs},
                metadata.endpoint(self.identity, "artifacts", 1): {"total_count": len(t.artifacts), "artifacts": t.artifacts}},
                "receipts": {str(k): v for k, v in t.receipts.items()}}
            for name, value in (("context", context), ("planner", PLANNER), ("transcript", transcript)):
                (files / (name + ".json")).write_text(json.dumps(value), encoding="utf-8")
            script = Path(collect.__file__).resolve()
            cmd = [sys.executable, str(script), "plan", "--checkout", str(self.root),
                   "--context", str(files / "context.json"), "--planner", str(files / "planner.json"), "--max-groups", "2"]
            planned = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
            self.assertEqual(planned.returncode, 0, planned.stderr)
            self.assertEqual(json.loads(planned.stdout)["plan"], self.plan())
            cmd[2] = "audit"
            cmd += ["--transcript", str(files / "transcript.json")]
            audited = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
            self.assertEqual(audited.returncode, 0, audited.stderr)
            self.assertTrue(json.loads(audited.stdout)["audit"]["complete"])
            transcript["receipts"]["201"]["log"] = "fixture-sensitive-sentinel"
            (files / "transcript.json").write_text(json.dumps(transcript), encoding="utf-8")
            incomplete = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
            self.assertEqual(incomplete.returncode, 1, incomplete.stderr)
            self.assertFalse(json.loads(incomplete.stdout)["audit"]["complete"])
            (files / "context.json").write_text('{"event":"pull_request","event":"push"}', encoding="utf-8")
            malformed = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
            self.assertEqual(malformed.returncode, 2)
            self.assertNotIn("fixture-sensitive-sentinel", malformed.stderr)
            self.assertNotIn(str(files), malformed.stderr)

    def test_non_pr_main_tag_manual_keep_legacy_all_without_collect(self):
        for event in ("push", "workflow_dispatch"):
            with self.subTest(event=event):
                t = Transport(self.plan())
                result = collect.collect(self.root, {"event": event}, dict(PLANNER, full="true"), t)
                self.assertEqual(result["path"], "legacy-all")
                self.assertFalse(result.get("complete", False))
                self.assertEqual((t.paths, t.downloads), ([], []))

    def test_planned_skip_preserves_skip_not_group_success(self):
        t = Transport(self.plan())
        result = collect.collect(self.root, {"event": "pull_request"}, dict(PLANNER, panel="false", mutations="changed"), t)
        self.assertEqual(result["path"], "planned-skip")
        self.assertFalse(result.get("complete", False))
        self.assertEqual((t.paths, t.downloads), ([], []))


if __name__ == "__main__":
    unittest.main()
