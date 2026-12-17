import json
import sys
import tempfile
import types
import unittest
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_rule_gen_pipeline import FakePool, _chain_corpus, _llm_resp, _make_args  # also puts scripts/ on sys.path

import hf_push  # noqa: E402  (same module object rule_gen_loop uses)
import rule_gen_loop  # noqa: E402


@dataclass
class FakeOp:
    path_in_repo: str
    path_or_fileobj: object


@dataclass
class FakeDelete:
    path_in_repo: str


# Stand-in for huggingface_hub so the tests run without it (and without network).
_FAKE_HUB = types.ModuleType("huggingface_hub")
_FAKE_HUB.CommitOperationAdd = FakeOp
_FAKE_HUB.CommitOperationDelete = FakeDelete
_FAKE_HUB.HfApi = lambda: (_ for _ in ()).throw(AssertionError("tests must inject an api"))


class FakeApi:
    def __init__(self, fail_times: int = 0, logged_in: bool = True):
        self.fail_times = fail_times
        self.logged_in = logged_in
        self.repos = []
        self.commits = []

    def whoami(self):
        if not self.logged_in:
            raise RuntimeError("401")
        return {"name": "tester"}

    def create_repo(self, repo_id, *, repo_type, private, exist_ok):
        self.repos.append((repo_id, repo_type, private, exist_ok))

    def create_commit(self, *, repo_id, repo_type, operations, commit_message, commit_description):
        if self.fail_times > 0:
            self.fail_times -= 1
            raise ConnectionError("hub down")
        files, deleted = {}, []
        for op in operations:
            if isinstance(op, FakeDelete):
                deleted.append(op.path_in_repo)
                continue
            src = op.path_or_fileobj
            files[op.path_in_repo] = src if isinstance(src, bytes) else Path(src).read_bytes()
        self.commits.append({"title": commit_message, "body": json.loads(commit_description), "files": files,
                             "deleted": deleted})


def _run(root: Path, api: FakeApi, out_name="out", **kw):
    src, step0_out = _chain_corpus(root) if not (root / "fp").exists() else (root / "fp", root / "step0")
    out_dir = root / out_name
    summary = rule_gen_loop.run_loop(
        _make_args(step0_out, src, out_dir, root, hf_repo="me/lean-upgrade", **kw),
        # Fixer never succeeds; rule gen finds the rename -> r_001, then a level-retry batch fixes D1.
        fixer_client=SimpleNamespace(chat=lambda m: _llm_resp("```lean\ndef d1 := OldApi\n```")),
        rulegen_client=SimpleNamespace(chat=lambda m: _llm_resp('{"renames": [{"old": "OldApi", "new": "NewApi"}]}')),
        old_pool=FakePool("v4.33.1"), new_pool=FakePool("v4.34.0"),
        emit_fn=lambda ver, rt, rel: (True, 0.0, 1),
        hf_api=api,
    )
    return summary, out_dir


@patch.dict(sys.modules, {"huggingface_hub": _FAKE_HUB})
class HFPushTests(unittest.TestCase):
    def test_failures_folder_is_pushed_incrementally_and_fixed_files_are_deleted(self):
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp)
            f = run / "failures"
            (f / "src" / "Definitions").mkdir(parents=True)
            (f / "index.jsonl").write_text('{"module": "Definitions.A"}\n')
            (f / "src" / "Definitions" / "A.lean").write_text("a")
            (f / "src" / "Definitions" / "B.lean").write_text("b")
            add, gone, state = hf_push.failures_changes(run, {})
            self.assertEqual(sorted(p for p, _ in add), ["failures/index.jsonl", "failures/src/Definitions/A.lean",
                                                         "failures/src/Definitions/B.lean"])
            self.assertEqual(gone, [])
            # B fixed (left the folder), the index changed, A unchanged
            (f / "src" / "Definitions" / "B.lean").unlink()
            (f / "index.jsonl").write_text("")
            add, gone, state2 = hf_push.failures_changes(run, state)
            self.assertEqual([p for p, _ in add], ["failures/index.jsonl"])
            self.assertEqual(gone, ["failures/src/Definitions/B.lean"])
            self.assertNotIn("failures/src/Definitions/B.lean", state2)
            (f / "src" / "Definitions" / ".env").write_text("x")
            with self.assertRaises(ValueError):
                hf_push.failures_changes(run, state2)

    def test_a_run_pushes_its_failures_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            api = FakeApi()
            _, out = _run(root, api)
            pushed = {p for c in api.commits for p in c["files"]}
            self.assertIn("failures/index.jsonl", pushed)
            self.assertIn("failures/README.md", pushed)
            state = json.loads((out / "hf_state.json").read_text())
            self.assertIn("failures/index.jsonl", state["failures_files"])

    def test_resuming_with_hf_repo_added_uploads_the_earlier_batches(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, step0_out = _chain_corpus(root)
            out_dir = root / "out"
            common = dict(fixer_client=SimpleNamespace(chat=lambda m: _llm_resp("```lean\ndef d1 := OldApi\n```")),
                          rulegen_client=SimpleNamespace(chat=lambda m: _llm_resp("{}")),
                          old_pool=FakePool("v4.33.1"), new_pool=FakePool("v4.34.0"),
                          emit_fn=lambda ver, rt, rel: (True, 0.0, 1))
            first = rule_gen_loop.run_loop(_make_args(step0_out, src, out_dir, root), **common)
            self.assertIsNone(first["hf_push"])
            api = FakeApi()
            again = rule_gen_loop.run_loop(_make_args(step0_out, src, out_dir, root, resume=True,
                                                      hf_repo="me/lean-upgrade"), hf_api=api, **common)
            n = first["batches_completed"]
            self.assertEqual(len(api.commits), n)
            self.assertEqual(again["hf_push"]["pushed"], n)

    def test_one_commit_per_batch_with_logs_ruleset_once_and_readme(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = FakeApi()
            summary, out_dir = _run(Path(tmp), api)

            self.assertEqual(api.repos, [("me/lean-upgrade", "dataset", False, True)])  # public by default
            self.assertEqual(summary["hf_push"]["pushed"], 3)
            self.assertEqual(summary["hf_push"]["pending"], [])
            self.assertEqual(len(api.commits), 3)
            c1, c2, c3 = api.commits
            self.assertTrue(c1["title"].startswith("b_001: level 0"))
            self.assertIn("hit rate 0.0%", c1["title"])
            self.assertEqual(c1["body"]["promoted"], "r_001")
            for i, c in enumerate(api.commits, 1):
                tag = f"b_{i:03d}"
                for name in ("batch_summary.json", "step2_logs.jsonl", "llm_logs.jsonl.gz"):
                    self.assertIn(f"batches/{tag}/{name}", c["files"])
                self.assertIn("README.md", c["files"])
                self.assertFalse(any("ruleset_and_logs" in p for p in c["files"]))
            # b_001's only file failed -> nothing to ship; b_002 (D1 via r_001) and b_003 (S1) ship
            # source + .olean tarballs of their level.
            self.assertFalse(any(p.endswith(".tar.gz") for p in c1["files"]))
            for c in (c2, c3):
                self.assertTrue(any(p.startswith("releases/") and p.endswith(".tar.gz") for p in c["files"]), c["files"].keys())
            # Each ruleset is uploaded with the first batch that used it, never again.
            self.assertTrue(any(p.startswith("rulesets/r_000/") for p in c1["files"]))
            self.assertTrue(any(p.startswith("rulesets/r_001/") for p in c2["files"]))
            self.assertFalse(any(p.startswith("rulesets/") for p in c3["files"]))
            self.assertIn("batches/b_001/promotion_report.json", c1["files"])

            # graph_status.jsonl.gz: every commit carries the cumulative per-file status.
            self.assertTrue(all("graph_status.jsonl.gz" in c["files"] for c in api.commits))
            import gzip
            import json
            with gzip.open(out_dir / "graph_status.jsonl.gz", "rt") as fh:
                gs = {r["module"]: r for r in map(json.loads, fh)}
            self.assertEqual(set(gs), {"Definitions.D1", "Solutions.S1"})      # one line per file
            d1, s1 = gs["Definitions.D1"], gs["Solutions.S1"]
            # D1: deferred in b_001, replaced by its b_002 record (fixed by the promoted r_001).
            self.assertEqual((d1["batch"], d1["status"], d1["new_status"], d1["changed"], d1["fixed_by"],
                              d1["ruleset"]), ("b_002", "fixed_by_rules", "ok", True, "rules", "r_001"))
            self.assertEqual((s1["status"], s1["changed"], s1["fixed_by"], s1["deps"]),
                             ("unchanged_ok", False, None, ["Definitions.D1"]))

            readme = c3["files"]["README.md"].decode()
            self.assertIn("r_001", readme)
            self.assertIn("100.0%", readme)  # r_001 fixed D1 in the level-retry batch
            self.assertTrue(readme.startswith("---\n"))
            state = json.loads((out_dir / "hf_state.json").read_text())
            self.assertEqual(state["pushed"], ["b_001", "b_002", "b_003"])
            self.assertEqual(state["rulesets"], ["r_000", "r_001"])

    def test_failed_push_is_retried_later(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = FakeApi(fail_times=2)  # b_001 exhausts its 2 attempts, then the Hub recovers
            with patch.object(hf_push.HFPublisher, "__init__", _fast_init):
                summary, out_dir = _run(Path(tmp), api)
            self.assertEqual(summary["hf_push"]["pending"], [])
            self.assertEqual(sorted(json.loads((out_dir / "hf_state.json").read_text())["pushed"]),
                             ["b_001", "b_002", "b_003"])
            self.assertIn("hub down", summary["hf_push"]["last_error"])

    def test_hub_outage_never_stops_the_run_and_resume_pushes_leftovers(self):
        with tempfile.TemporaryDirectory() as tmp:
            down = FakeApi(fail_times=10**6)
            with patch.object(hf_push.HFPublisher, "__init__", _fast_init):
                summary, out_dir = _run(Path(tmp), down)
            self.assertEqual(summary["batches_completed"], 3)
            self.assertEqual(sorted(summary["hf_push"]["pending"]), ["b_001", "b_002", "b_003"])
            self.assertEqual(down.commits, [])

            up = FakeApi()
            summary, _ = _run(Path(tmp), up, resume=True)  # nothing left to compute; leftovers are pushed
            self.assertEqual(summary["hf_push"]["pending"], [])
            self.assertEqual(sorted(c["title"][:5] for c in up.commits), ["b_001", "b_002", "b_003"])

    def test_not_logged_in_fails_before_any_compute(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(RuntimeError, "not logged in"):
                _run(Path(tmp), FakeApi(logged_in=False))
            self.assertFalse((Path(tmp) / "out" / "rulesets").exists())

    def test_fresh_run_forgets_previous_push_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            _run(Path(tmp), FakeApi())
            api = FakeApi()
            _run(Path(tmp), api)  # same --out, no --resume
            self.assertTrue(any(p.startswith("rulesets/r_000/") for p in api.commits[0]["files"]))

    def test_secret_files_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            api = FakeApi()
            _, out_dir = _run(Path(tmp), api)
            (out_dir / "rulesets" / "r_001" / "hf_token.txt").write_text("x")
            with self.assertRaises(Exception):
                hf_push.batch_files(out_dir, "b_002")
            for name in ("secrets.json", ".env", "prod.env", "my_token"):
                self.assertTrue(hf_push._is_secret(Path(name)), name)
            self.assertFalse(hf_push._is_secret(Path("batch_summary.json")))


_orig_init = hf_push.HFPublisher.__init__


def _fast_init(self, *a, **kw):
    kw.update(max_attempts=2, retry_delay_s=0, sleep=lambda s: None)
    _orig_init(self, *a, **kw)


if __name__ == "__main__":
    unittest.main()
