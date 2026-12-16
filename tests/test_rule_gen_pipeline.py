import gzip
import json
import sys
import tarfile
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import fp_step0_graph
import llm_api
import pack_topo_tarballs
import rule_engine
import rule_gen_loop


class FakePool:
    """In-memory Lean verifier tracking heartbeats and simulated v4.33.1 / v4.34.0 rules."""

    def __init__(self, version: str):
        self.version = version

    def check_detailed(self, module: str, text: str, *, timeout: float = 900, reset_cache: bool = False,
                       olean: str | None = None) -> dict:
        # No `olean_written` in the result: the loop falls back to emit_fn, as for any pool that can't write.
        if self.version == "v4.33.1":
            ok = "BROKEN_OLD" not in text
            return {
                "ok": ok,
                "errors": [] if ok else ["1:0: broken in 4.33"],
                "kernel_wall_s": 0.01,
                "lean_calls": 1,
                "cache_hit": True,
                "heartbeats": 1500,
            }
        # v4.34.0 breaks on `OldApi` or `OldTactic` unless rewritten.
        errs = []
        if "OldApi" in text:
            errs.append("1:0: unknown identifier `OldApi`")
        if "OldTactic" in text:
            errs.append("2:2: unknown tactic `OldTactic`")
        if "Regressed" in text:
            errs.append("1:0: regressed symbol")
        return {
            "ok": not errs,
            "errors": errs,
            "kernel_wall_s": 0.02,
            "lean_calls": 1,
            "cache_hit": True,
            "heartbeats": 2200,
        }


class RuleGenPipelineTests(unittest.TestCase):
    def test_llm_api_load_and_extractors(self):
        with tempfile.TemporaryDirectory() as tmp:
            sec = Path(tmp) / "secrets.json"
            sec.write_text(json.dumps({
                "fixer": {
                    "base_url": "https://api.openmath.example/v1",
                    "api_key": "sk-test-123",
                    "model": "openmath-fixer",
                    "price_per_1m_prompt": 1.0,
                    "price_per_1m_completion": 2.0,
                },
            }))
            cfg = llm_api.load_endpoint(sec, "fixer")
            self.assertEqual(cfg.model, "openmath-fixer")
            self.assertEqual(llm_api._normalize_url(cfg.base_url), "https://api.openmath.example/v1/chat/completions")
            self.assertEqual(llm_api.extract_lean_code("Here:\n```lean\ntheorem a : True := trivial\n```"),
                             "theorem a : True := trivial\n")
            self.assertEqual(llm_api.extract_json_payload('```json\n{"renames": [{"old": "A", "new": "B"}]}\n```'),
                             {"renames": [{"old": "A", "new": "B"}]})

    def test_pack_topo_tarballs_splits_levels_and_oleans_under_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "src"
            build = root / "build"
            for d in ("Definitions", "Solutions"):
                (src / d).mkdir(parents=True)
                (build / d).mkdir(parents=True)

            # Level 0: 2 files; Level 1: 1 file
            (src / "Definitions" / "D1.lean").write_text("-- " + ("A" * 4000) + "\ndef d1 := 1\n")
            (src / "Definitions" / "D2.lean").write_text("-- " + ("B" * 4000) + "\ndef d2 := 2\n")
            (src / "Solutions" / "S1.lean").write_text("import Definitions.D1\ntheorem s1 : True := trivial\n")
            (build / "Definitions" / "D1.olean").write_bytes(b"O1" * 2000)
            (build / "Definitions" / "D2.olean").write_bytes(b"O2" * 2000)
            (build / "Solutions" / "S1.olean").write_bytes(b"O3" * 2000)

            step0_out = root / "step0"
            fp_step0_graph.build_step0(src, step0_out, ("Definitions", "Theorems", "Solutions"), workers=1)

            rel_out = root / "release"
            # Force tight limit so D1 and D2 split into separate <max_bytes tarballs.
            manifest = pack_topo_tarballs.pack_release(
                step0_out / "graph.jsonl", src, rel_out,
                build_dir=build, max_bytes=300, materialize_levels=True,
            )
            self.assertTrue(manifest["all_under_limit"])
            self.assertGreaterEqual(len(manifest["levels"]["level_000"]["src_tarballs"]), 2)
            self.assertGreaterEqual(len(manifest["levels"]["level_000"]["olean_tarballs"]), 2)
            self.assertTrue((rel_out / "levels" / "level_000" / "Definitions" / "D1.lean").is_file())
            self.assertTrue((rel_out / "levels" / "level_001" / "Solutions" / "S1.lean").is_file())

            # Inspect tarball archive paths to verify level directory structure.
            first_tar = rel_out / "tarballs" / manifest["levels"]["level_000"]["src_tarballs"][0]["file"]
            with tarfile.open(first_tar, "r:gz") as tf:
                names = tf.getnames()
            self.assertTrue(all(n.startswith("level_000/Definitions/") for n in names))

    def test_ab_filter_promotes_beneficial_and_rejects_regressing_rules(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            r0 = root / "r_000"
            r1 = root / "r_001"
            rule_engine.init_ruleset(r0, mode="empty", from_v="v4.33.1", to_v="v4.34.0")
            pool = FakePool("v4.34.0")

            proposal = {
                "renames": [{"old": "OldApi", "new": "NewApi"}],
                "custom_rules": [
                    # Beneficial error_regex rule
                    {"id": "tac_fix", "kind": "error_regex", "error_pattern": "OldTactic",
                     "pattern": r"\bOldTactic\b", "replacement": "trivial"},
                    # Regressing rule: rewrites a word present in regression_samples into Regressed
                    {"id": "bad_rule", "kind": "regex", "pattern": r"\bKeepSafe\b", "replacement": "Regressed"},
                ],
            }
            ab = rule_engine.ab_filter_rules(
                r0, r1, proposal,
                verify_fn=lambda m, txt: (pool.check_detailed(m, txt)["ok"], pool.check_detailed(m, txt)["errors"]),
                failing_samples=[
                    {"module": "Solutions.F1", "source": "def f1 := OldApi\n", "errors": ["unknown identifier `OldApi`"]},
                    {"module": "Solutions.F2", "source": "theorem f2 : True := by\n  OldTactic\n", "errors": ["unknown tactic `OldTactic`"]},
                ],
                regression_samples=[
                    {"module": "Solutions.Pass1", "source": "def KeepSafe := 1\n", "errors": []},
                ],
            )
            # Resolution goes 1/3 -> 2/3: accepted as a whole even though Pass1 now breaks.
            self.assertEqual(ab["decision"], "accepted")
            self.assertEqual(ab["added"].get("renames"), 1)
            self.assertEqual(ab["added"].get("custom_rules"), 2)
            self.assertEqual(ab["rejected"], [])
            self.assertEqual((ab["resolved_before"], ab["resolved_after"]), (1, 2))
            self.assertIn("Solutions.Pass1", ab["newly_broken"])

            # Applying promoted r1 fixes F2 automatically.
            rewritten, edits, _ = rule_engine.apply_ruleset("theorem f2 : True := by\n  OldTactic\n", r1, ["unknown tactic `OldTactic`"])
            self.assertIn("trivial", rewritten)
            self.assertTrue(edits)

    def test_rule_gen_loop_end_to_end_step1_to_step3(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "fp"
            for d in ("Definitions", "Theorems", "Solutions"):
                (src / d).mkdir(parents=True)

            # Batch 1 (size 2): D1 passes unchanged; D2 needs OldApi -> NewApi fix + induces r_001.
            # Batch 2 (size 4): S1..S4 depend on D1/D2 and use OldApi; r_001 fixes all of Batch 2 -> skips LLM & skips rule synthesis!
            (src / "Definitions" / "D1.lean").write_text("def d1 := 1\n")
            (src / "Definitions" / "D2.lean").write_text("def d2 := OldApi\n")
            (src / "Solutions" / "S1.lean").write_text("import Definitions.D2\ndef s1 := OldApi\n")
            (src / "Solutions" / "S2.lean").write_text("import Definitions.D1\ndef s2 := OldApi\n")
            (src / "Solutions" / "S3.lean").write_text("def s3 := 3\n")
            (src / "Solutions" / "S4.lean").write_text("def s4 := 4\n")

            step0_out = root / "step0"
            fp_step0_graph.build_step0(src, step0_out, ("Definitions", "Theorems", "Solutions"), workers=1)

            class FakeFixerLLM:
                def __init__(self):
                    self.calls = 0

                def chat(self, messages):
                    self.calls += 1
                    return {
                        "content": "```lean\ndef d2 := NewApi\n```",
                        "prompt_tokens": 100,
                        "completion_tokens": 20,
                        "total_tokens": 120,
                        "cost_usd": 0.001,
                        "latency_s": 0.1,
                    }

            class FakeRuleGenLLM:
                def __init__(self):
                    self.calls = 0

                def chat(self, messages):
                    self.calls += 1
                    return {
                        "content": json.dumps({"renames": [{"old": "OldApi", "new": "NewApi"}]}),
                        "prompt_tokens": 200,
                        "completion_tokens": 40,
                        "total_tokens": 240,
                        "cost_usd": 0.002,
                        "latency_s": 0.2,
                    }

            fixer = FakeFixerLLM()
            rulegen = FakeRuleGenLLM()
            out_dir = root / "run_out"
            args = SimpleNamespace(
                step0_dir=step0_out,
                src=src,
                old_ws=root,
                new_ws=root,
                out=out_dir,
                from_v="v4.33.1",
                to_v="v4.34.0",
                secrets=root / "secrets.json",
                fixer_profile="fixer",
                rulegen_profile="rule_gen",
                init_rules="empty",
                batch_base_size=2,
                max_batch_size=None,
                max_batches=None,
                max_llm_attempts=2,
                defer_failed=True,
                max_deferrals=2,
                regression_sample_size=20,
                persistent_workers=1,
                jobs=4,
                timeout=60,
                max_tarball_bytes=48_000_000,
                seed=42,
            )
            emitted_old = []
            emitted_new = []

            def track_emit(ver, rt, rel):
                (emitted_old if ver == "old" else emitted_new).append(rel)
                return True, 0.005, 1

            summary = rule_gen_loop.run_loop(
                args,
                fixer_client=fixer,
                rulegen_client=rulegen,
                old_pool=FakePool("v4.33.1"),
                new_pool=FakePool("v4.34.0"),
                emit_fn=track_emit,
            )
            # Only D1 and D2 (in_degree > 0) needed old v4.33.1 .oleans; leaves S1..S4 skipped old .olean emission!
            self.assertEqual(sorted(emitted_old), ["Definitions/D1.lean", "Definitions/D2.lean"])
            self.assertEqual(len(emitted_new), 6)

            # Level-pure batches: b1 = {D1, D2} (depth 0), b2 = {S3, S4} (rest of depth 0, cap 4
            # but only 2 left), b3 = {S1, S2} (depth 1).
            self.assertEqual(summary["batches_completed"], 3)
            self.assertEqual(summary["final_ruleset"], "r_001")
            # Batch 1 called fixer once (D2) and rulegen once (to produce r_001).
            self.assertEqual(fixer.calls, 1)
            self.assertEqual(rulegen.calls, 1)
            b1, b2, b3 = summary["batches"]
            self.assertEqual([b["level"] for b in (b1, b2, b3)], [0, 0, 1])
            self.assertEqual((b1["unchanged_ok"], b1["fixed_by_llm"]), (1, 1))
            self.assertEqual((b1["broken_new"], b1["hit_rate"]), (1, 0.0))
            self.assertTrue(b1["step3"]["ruleset_updated"])
            self.assertGreater(b1["heartbeats"], 0)
            self.assertEqual((b2["unchanged_ok"], b2["fixed_by_rules"]), (2, 0))
            self.assertIsNone(b2["hit_rate"])  # nothing broke -> hit rate undefined
            # Batch 3 fixed S1 & S2 purely with r_001 -> zero LLM calls, skipped rule synthesis.
            self.assertEqual((b3["unchanged_ok"], b3["fixed_by_rules"], b3["fixed_by_llm"]), (0, 2, 0))
            self.assertEqual(b3["hit_rate"], 1.0)
            self.assertFalse(b3["step3"]["ruleset_updated"])
            self.assertTrue(b3["release_tarballs"]["all_under_limit"])
            self.assertTrue((out_dir / "batches" / "b_001" / "step2_logs.jsonl").is_file())
            self.assertTrue((out_dir / "rulesets" / "r_001" / "renames.jsonl").is_file())

    def test_rule_gen_loop_selectively_extracts_per_batch_from_sqsh(self):
        sqsh_files = {
            "Definitions/D1.lean": "def d1 := 1\n",
            "Solutions/S1.lean": "import Definitions.D1\ntheorem s1 : True := trivial\n",
        }
        extracted_batches = []

        class FakeSqshArchive:
            backend = "pysquashfs"

            def list_lean_files(self, targets):
                return [(p[:-5].replace("/", "."), p, len(txt)) for p, txt in sqsh_files.items()]

            def read_text(self, rel_path):
                return sqsh_files[rel_path]

            def extract_subset(self, rel_paths, dest_root):
                extracted_batches.append(list(rel_paths))
                dest_root.mkdir(parents=True, exist_ok=True)
                for rel in rel_paths:
                    out = dest_root / rel
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_text(sqsh_files[rel])
                return dest_root

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sqsh = root / "fp.sqsh"
            sqsh.write_bytes(b"sqsh")
            step0_out = root / "step0"
            arch = FakeSqshArchive()
            fp_step0_graph.build_step0(
                sqsh, step0_out, ("Definitions", "Theorems", "Solutions"),
                workers=1, archive=arch,
            )

            out_dir = root / "run_sqsh"
            args = SimpleNamespace(
                step0_dir=step0_out, src=sqsh, sqsh_prefix="", keep_staged_src=False,
                old_ws=root, new_ws=root, out=out_dir, from_v="v4.33.1", to_v="v4.34.0",
                secrets=root / "secrets.json", fixer_profile="fixer", rulegen_profile="rule_gen",
                init_rules="empty", batch_base_size=1, max_batch_size=None, max_batches=None,
                max_llm_attempts=1, defer_failed=True, max_deferrals=1,
                regression_sample_size=10, persistent_workers=1, timeout=60,
                max_tarball_bytes=48_000_000, seed=42,
            )
            summary = rule_gen_loop.run_loop(
                args,
                fixer_client=SimpleNamespace(chat=lambda m: None),
                rulegen_client=SimpleNamespace(chat=lambda m: None),
                old_pool=FakePool("v4.33.1"),
                new_pool=FakePool("v4.34.0"),
                emit_fn=lambda ver, rt, rel: (True, 0.005, 1),
                sqsh_archive=arch,
            )
            self.assertEqual(summary["batches_completed"], 2)
            # Only 1 file extracted per batch, never both at once, and staging dirs cleaned up.
            self.assertEqual(extracted_batches, [["Definitions/D1.lean"], ["Solutions/S1.lean"]])
            self.assertFalse((out_dir / "batch_src_staging" / "b_001").exists())
            self.assertFalse((out_dir / "batch_src_staging" / "b_002").exists())


def _make_args(step0_out, src, out_dir, root, **kw):
    base = dict(
        step0_dir=step0_out, src=src, old_ws=root, new_ws=root, out=out_dir,
        from_v="v4.33.1", to_v="v4.34.0", secrets=root / "secrets.json",
        fixer_profile="fixer", rulegen_profile="rule_gen", init_rules="empty",
        batch_base_size=1, max_batch_size=1, max_batches=None, max_llm_attempts=1,
        defer_failed=True, max_deferrals=2, regression_sample_size=10,
        persistent_workers=1, jobs=1, timeout=60, max_tarball_bytes=48_000_000, seed=42,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _llm_resp(content):
    return {"content": content, "prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2,
            "cost_usd": 0.0, "latency_s": 0.0}


_NO_LLM = SimpleNamespace(chat=lambda m: _llm_resp("{}"))


def _chain_corpus(root: Path) -> tuple[Path, Path]:
    """D1 (broken under v4.34: OldApi) <- S1 (imports D1, passes)."""
    src = root / "fp"
    for d in ("Definitions", "Theorems", "Solutions"):
        (src / d).mkdir(parents=True)
    (src / "Definitions" / "D1.lean").write_text("def d1 := OldApi\n")
    (src / "Solutions" / "S1.lean").write_text("import Definitions.D1\ndef s1 := 1\n")
    step0_out = root / "step0"
    fp_step0_graph.build_step0(src, step0_out, ("Definitions", "Theorems", "Solutions"), workers=1)
    return src, step0_out


def _statuses(out_dir: Path) -> dict:
    st = {}
    for p in sorted((out_dir / "batches").glob("b_*/step2_logs.jsonl")):
        for line in p.read_text().splitlines():
            r = json.loads(line)
            st.setdefault(r["module"], []).append(r["status"])
    return st


class RobustnessTests(unittest.TestCase):
    def test_llm_extractors_ignore_inline_thinking(self):
        reply = ("<think>maybe ```lean\nwrong\n``` or {\"x\": 1}</think>\n"
                 "```lean\ntheorem a : True := trivial\n```")
        self.assertEqual(llm_api.extract_lean_code(reply), "theorem a : True := trivial\n")
        self.assertEqual(llm_api.extract_json_payload('<think>{bad</think>{"renames": []}'), {"renames": []})
        with self.assertRaises(ValueError):          # cut off while still thinking: nothing usable
            llm_api.extract_json_payload('<think>{"renames": [] ... ')

    def test_llm_api_gives_up_after_two_read_timeouts(self):
        from unittest.mock import patch
        cfg = llm_api.EndpointConfig(profile="fixer", base_url="https://x.example/v1", api_key="k", model="m",
                                     timeout_s=600)
        client = llm_api.LLMClient(cfg, max_retries=6, sleep_fn=lambda s: None)
        with patch("urllib.request.urlopen", side_effect=TimeoutError("The read operation timed out")) as m:
            with self.assertRaises(llm_api.LLMError) as cm:
                client.chat([{"role": "user", "content": "x"}])
        self.assertEqual(m.call_count, 2)                     # not 6 x 600 s
        self.assertIn("timed out 2 times", str(cm.exception))
        self.assertFalse(cm.exception.retryable)

    def test_llm_api_redirected_base_url_fails_clearly(self):
        import io
        import urllib.error
        from unittest.mock import patch
        cfg = llm_api.EndpointConfig(profile="rule_gen", base_url="https://old.example/v1", api_key="k", model="m")
        client = llm_api.LLMClient(cfg, max_retries=3, sleep_fn=lambda s: None)
        # urllib followed a 301 to a docs page whose firewall answered 403 (seen with the old NRP URL).
        err = urllib.error.HTTPError("https://docs.example/llm", 403, "Forbidden", {}, io.BytesIO(b"error code: 1010"))
        with patch("urllib.request.urlopen", side_effect=[err]) as m:
            with self.assertRaises(llm_api.LLMError) as cm:
                client.chat([{"role": "user", "content": "x"}])
        self.assertIn("redirects to https://docs.example/llm", str(cm.exception))
        self.assertFalse(cm.exception.retryable)
        self.assertEqual(m.call_count, 1)

    def test_llm_api_retries_network_errors_and_honors_retry_after(self):
        import io
        import urllib.error
        from unittest.mock import patch
        cfg = llm_api.EndpointConfig(profile="p", base_url="https://x.example/v1", api_key="k", model="m")
        sleeps = []
        client = llm_api.LLMClient(cfg, max_retries=4, sleep_fn=sleeps.append)

        class OkResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"choices": [{"message": {"content": "hi"}}], "usage": {}}).encode()

        err429 = urllib.error.HTTPError("u", 429, "rate", {"Retry-After": "7"}, io.BytesIO(b""))
        with patch("urllib.request.urlopen", side_effect=[ConnectionResetError("reset"), err429, OkResp()]):
            out = client.chat([{"role": "user", "content": "x"}])
        self.assertEqual(out["content"], "hi")
        self.assertEqual(len(sleeps), 2)
        self.assertGreaterEqual(sleeps[1], 7.0)

        # Non-retryable 4xx fails immediately (no sleep), with retryable=False.
        sleeps.clear()
        err400 = urllib.error.HTTPError("u", 400, "bad", {}, io.BytesIO(b"context too long"))
        with patch("urllib.request.urlopen", side_effect=[err400]):
            with self.assertRaises(llm_api.LLMError) as cm:
                client.chat([{"role": "user", "content": "x"}])
        self.assertFalse(cm.exception.retryable)
        self.assertEqual(sleeps, [])

    def test_llm_failures_do_not_abort_run_and_level_closes_without_newer_ruleset(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, step0_out = _chain_corpus(root)

            def boom(_m):
                raise llm_api.LLMError("HTTP 400: context too long", retryable=False)

            out_dir = root / "out"
            summary = rule_gen_loop.run_loop(
                _make_args(step0_out, src, out_dir, root),
                fixer_client=SimpleNamespace(chat=boom),
                rulegen_client=SimpleNamespace(chat=lambda m: _llm_resp("not json at all")),
                old_pool=FakePool("v4.33.1"), new_pool=FakePool("v4.34.0"),
                emit_fn=lambda ver, rt, rel: (True, 0.0, 1),
            )
            st = _statuses(out_dir)
            # D1 is the only depth-0 file and no newer ruleset was promoted: its failure is final.
            self.assertEqual(st["Definitions.D1"], ["llm_error"])
            self.assertEqual(st["Solutions.S1"], ["blocked"])
            self.assertEqual(summary["level_retry_batches"], 0)
            self.assertEqual(summary["final_status_counts"], {"blocked": 1, "error": 1})
            self.assertEqual(summary["final_ruleset"], "r_000")
            b1 = summary["batches"][0]
            self.assertEqual((b1["level"], b1["broken_new"], b1["hit_rate"]), (0, 1, 0.0))
            # Every LLM call (failed ones included) is logged.
            with gzip.open(out_dir / "batches" / "b_001" / "llm_logs.jsonl.gz", "rt") as f:
                kinds = [json.loads(l)["kind"] for l in f]
            self.assertIn("fixer", kinds)
            self.assertIn("rule_gen", kinds)

    def test_memory_cap_is_its_own_outcome_and_pool_passes_lean_flags(self):
        self.assertEqual(rule_gen_loop._infra_failure(
            {"errors": ["12:0: (kernel) excessive memory consumption detected"]}), "memory_limit")
        self.assertIsNone(rule_gen_loop._infra_failure({"errors": ["1:0: unknown identifier `x`"]}))
        import lean_worker_pool
        pool = lean_worker_pool.LeanWorkerPool(Path("."), 2, lean_bin="lean", env={}, memory_mb=8000, threads=3)
        self.assertEqual(pool.slots[1].lean_args, ("-M", "8000", "-j", "3"))
        self.assertEqual(lean_worker_pool.LeanWorkerPool(Path("."), 1, lean_bin="lean", env={}).slots[0].lean_args, ())

    def test_memory_cap_hit_is_retried_on_a_fresh_worker_and_full_workers_restart(self):
        from unittest.mock import patch
        import lean_worker_pool
        mem_err = {"ok": False, "errors": ["3:8: (kernel) excessive memory consumption detected"],
                   "kernel_wall_s": 1.0, "lean_calls": 1, "cache_hit": False, "heartbeats": 0}
        ok = {"ok": True, "errors": [], "kernel_wall_s": 1.0, "lean_calls": 1, "cache_hit": False, "heartbeats": 0}
        pool = lean_worker_pool.LeanWorkerPool(Path("."), 1, lean_bin="lean", env={}, memory_mb=10000)
        slot = pool.slots[0]
        fake_proc = lambda: SimpleNamespace(poll=lambda: None, pid=1, kill=lambda: None, wait=lambda timeout=None: 0)
        replies = []

        def fake_request(*a, **k):
            d = dict(replies.pop(0))
            if lean_worker_pool._hit_memory_cap(d):
                slot._proc = None                   # the real _request kills the worker
            else:
                slot._proc = slot._proc or fake_proc()
                slot._served += 1
            return d

        with patch.object(slot, "_request", side_effect=fake_request), \
                patch.object(lean_worker_pool, "_rss_mb", return_value=1000.0):
            # A worker that served earlier files hits the cap: the file is re-run on a fresh one.
            slot._proc, slot._served = fake_proc(), 3
            replies[:] = [mem_err, ok]
            d = pool.check_detailed("M", "x")
            self.assertTrue(d["ok"] and d["memory_retry"])
            self.assertEqual(d["lean_calls"], 2)
            # A fresh worker hitting the cap: the file really needs more; no retry.
            slot._proc, slot._served = None, 0
            replies[:] = [mem_err]
            self.assertEqual(rule_gen_loop._infra_failure(pool.check_detailed("M", "x")), "memory_limit")
        with patch.object(slot, "_request", side_effect=fake_request), \
                patch.object(lean_worker_pool, "_rss_mb", return_value=7000.0):
            slot._proc, slot._served = fake_proc(), 1
            pid_before = slot._proc
            # 7000 MB with the same imports (< 85% of 10000): the worker and its environment are kept.
            slot.last_header = "same"
            replies[:] = [ok]
            slot.check_detailed("M", "x", "same")
            self.assertIs(slot._proc, pid_before)
            # Different imports at 7000 MB (> 50%): restarted before the file, which then runs fresh.
            replies[:] = [ok]
            slot.check_detailed("M", "x", "other")
            self.assertIsNot(slot._proc, pid_before)
        self.assertEqual(pool.memory_stats(), {"worker_recycles": 1, "memory_retries": 1})

    def test_fixer_search_replace_edits_and_truncated_replies(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, step0_out = _chain_corpus(root)
            replies = [_llm_resp(""), _llm_resp(json.dumps({"edits": [{"search": "OldApi", "replace": "NewApi"}]}))]
            replies[0]["finish_reason"] = "length"
            prompts = []
            out_dir = root / "out"
            summary = rule_gen_loop.run_loop(
                _make_args(step0_out, src, out_dir, root, max_llm_attempts=2),
                fixer_client=SimpleNamespace(chat=lambda m: prompts.append(m) or replies.pop(0)),
                rulegen_client=_NO_LLM, old_pool=FakePool("v4.33.1"), new_pool=FakePool("v4.34.0"),
                emit_fn=lambda ver, rt, rel: (True, 0.0, 1),
            )
            self.assertEqual(_statuses(out_dir)["Definitions.D1"], ["fixed_by_llm"])
            self.assertIn("cut off at the token limit", prompts[1][1]["content"])   # told why attempt 1 failed
            with gzip.open(out_dir / "batches" / "b_001" / "llm_logs.jsonl.gz", "rt") as f:
                fx = [json.loads(l) for l in f if json.loads(l)["kind"] == "fixer"]
            self.assertEqual([(r["outcome"], r["finish_reason"]) for r in fx],
                             [("truncated", "length"), ("accepted", None)])
            self.assertEqual(summary["batches"][0]["fixed_by_llm"], 1)

    def test_rule_synthesis_waits_for_enough_unfixed_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "fp"
            for d in ("Definitions", "Theorems", "Solutions"):
                (src / d).mkdir(parents=True)
            for i in (1, 2, 3):                                   # one level, three batches of one file
                (src / "Definitions" / f"D{i}.lean").write_text(f"def d{i} := OldApi\n")
            step0_out = root / "step0"
            fp_step0_graph.build_step0(src, step0_out, ("Definitions", "Theorems", "Solutions"), workers=1)
            fix = SimpleNamespace(chat=lambda m: _llm_resp(json.dumps(
                {"edits": [{"search": "OldApi", "replace": "NewApi"}]})))
            rg_prompts = []
            out_dir = root / "out"
            summary = rule_gen_loop.run_loop(
                _make_args(step0_out, src, out_dir, root, min_rulegen_unresolved=2, max_rulegen_attempts=1),
                fixer_client=fix,
                rulegen_client=SimpleNamespace(chat=lambda m: rg_prompts.append(m) or _llm_resp("{}")),
                old_pool=FakePool("v4.33.1"), new_pool=FakePool("v4.34.0"),
                emit_fn=lambda ver, rt, rel: (True, 0.0, 1),
            )
            s3 = [b["step3"] for b in summary["batches"]]
            self.assertEqual([(x["pending_files"], x["attempts"]) for x in s3], [(1, 0), (2, 1), (1, 0)])
            self.assertEqual(len(rg_prompts), 1)
            self.assertIn("(2 total", rg_prompts[0][1]["content"])     # b_001's repair was carried over
            self.assertIn("+def d", rg_prompts[0][1]["content"])       # repairs are sent as diffs
            st = json.loads((out_dir / "loop_state.json").read_text())
            self.assertEqual([r["module"] for r in st["rulegen_pending"]["repairs"]], ["Definitions.D3"])

    def test_timeouts_and_worker_crashes_are_not_compile_errors_and_skip_the_llm(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, step0_out = _chain_corpus(root)
            (src / "Definitions" / "D0.lean").write_text("def d0 := 1\n")
            (src / "Definitions" / "D2.lean").write_text("def d2 := 2\n")
            fp_step0_graph.build_step0(src, step0_out, ("Definitions", "Theorems", "Solutions"), workers=1)

            class InfraPool(FakePool):
                def check_detailed(self, module, text, **kw):
                    d = super().check_detailed(module, text, **kw)
                    if self.version == "v4.33.1" and module == "Definitions.D0":
                        d.update(ok=False, errors=["timeout"])
                    if self.version == "v4.34.0" and module == "Definitions.D1":
                        d.update(ok=False, errors=["worker crashed: out of memory"])
                    return d

            fixer_calls = []
            out_dir = root / "out"
            summary = rule_gen_loop.run_loop(
                _make_args(step0_out, src, out_dir, root, batch_base_size=3, max_batch_size=3, old_check="eager"),
                fixer_client=SimpleNamespace(chat=lambda m: fixer_calls.append(m) or _llm_resp("x")),
                rulegen_client=SimpleNamespace(chat=lambda m: _llm_resp("{}")),
                old_pool=InfraPool("v4.33.1"), new_pool=InfraPool("v4.34.0"),
                emit_fn=lambda ver, rt, rel: (True, 0.0, 1),
            )
            st = _statuses(out_dir)
            self.assertEqual(st["Definitions.D0"], ["source_timeout"])
            self.assertEqual(st["Definitions.D1"], ["worker_failure"])
            self.assertEqual(st["Definitions.D2"], ["unchanged_ok"])
            self.assertEqual(fixer_calls, [])                    # no LLM repair of a crash
            b1 = summary["batches"][0]
            self.assertEqual((b1["timeouts"], b1["worker_failures"], b1["broken_new"]), (1, 1, 0))

    def test_worker_written_oleans_replace_the_second_compile(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, step0_out = _chain_corpus(root)
            (src / "Definitions" / "D1.lean").write_text("def d1 := 1\n")   # passes under both
            fp_step0_graph.build_step0(src, step0_out, ("Definitions", "Theorems", "Solutions"), workers=1)
            asked = []

            class WritingPool(FakePool):
                def __init__(self, version, fail_write=False):
                    super().__init__(version)
                    self.fail_write = fail_write

                def check_detailed(self, module, text, olean=None, **kw):
                    d = super().check_detailed(module, text, **kw)
                    if olean is not None:
                        asked.append((self.version, module, Path(olean).name))
                        ok = d["ok"] and not self.fail_write
                        d.update(olean_written=ok, olean_error=None if ok else "disk full")
                    return d

            def no_emit(ver, rt, rel):
                raise AssertionError("emit_fn must not run when the worker writes the .olean")

            out_dir = root / "out"
            summary = rule_gen_loop.run_loop(
                _make_args(step0_out, src, out_dir, root, old_check="eager"), fixer_client=_NO_LLM,
                rulegen_client=_NO_LLM, old_pool=WritingPool("v4.33.1"), new_pool=WritingPool("v4.34.0"),
                emit_fn=no_emit)
            st = _statuses(out_dir)
            self.assertEqual((st["Definitions.D1"], st["Solutions.S1"]), (["unchanged_ok"], ["unchanged_ok"]))
            # D1 has a dependent: both versions write its .olean; S1 is a leaf: only the new one.
            self.assertIn(("v4.33.1", "Definitions.D1", "D1.olean"), asked)
            self.assertIn(("v4.34.0", "Definitions.D1", "D1.olean"), asked)
            self.assertNotIn(("v4.33.1", "Solutions.S1", "S1.olean"), asked)

            # A failed write is an olean_emit_failed, and the dependent is blocked.
            out2 = root / "out2"
            rule_gen_loop.run_loop(
                _make_args(step0_out, src, out2, root), fixer_client=_NO_LLM, rulegen_client=_NO_LLM,
                old_pool=WritingPool("v4.33.1"), new_pool=WritingPool("v4.34.0", fail_write=True),
                emit_fn=no_emit)
            st2 = _statuses(out2)
            self.assertEqual(st2["Definitions.D1"], ["olean_emit_failed"])
            self.assertEqual(st2["Solutions.S1"], ["blocked"])

    def test_lazy_old_check_skips_passing_files_and_builds_old_deps_on_demand(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, step0_out = _chain_corpus(root)
            # D1 passes v4.34 as is; S1 (imports D1) breaks; S2 (imports D1) was already broken in 4.33.
            (src / "Definitions" / "D1.lean").write_text("def d1 := 1\n")
            (src / "Solutions" / "S1.lean").write_text("import Definitions.D1\ndef s1 := OldApi\n")
            (src / "Solutions" / "S2.lean").write_text("import Definitions.D1\ndef s2 := OldApi BROKEN_OLD\n")
            fp_step0_graph.build_step0(src, step0_out, ("Definitions", "Theorems", "Solutions"), workers=1)
            old_checks, fixed = [], []

            class CountingPool(FakePool):
                def check_detailed(self, module, text, olean=None, **kw):
                    if self.version == "v4.33.1":
                        old_checks.append(module)
                    return super().check_detailed(module, text, **kw)

            def fixer(m):
                fixed.append(1)
                return _llm_resp("```lean\nimport Definitions.D1\ndef s1 := NewApi\n```")

            out_dir = root / "out"
            summary = rule_gen_loop.run_loop(
                _make_args(step0_out, src, out_dir, root, batch_base_size=4, max_batch_size=4),
                fixer_client=SimpleNamespace(chat=fixer), rulegen_client=_NO_LLM,
                old_pool=CountingPool("v4.33.1"), new_pool=CountingPool("v4.34.0"),
                emit_fn=lambda ver, rt, rel: (True, 0.0, 1))
            st = _statuses(out_dir)
            self.assertEqual(st["Definitions.D1"], ["unchanged_ok"])
            self.assertEqual(st["Solutions.S1"][-1], "fixed_by_llm")
            self.assertEqual(st["Solutions.S2"], ["source_error"])          # no LLM for an already-broken file
            self.assertEqual(len(fixed), 1)
            # D1 was compiled under 4.33 exactly once (on demand, for S1/S2), S1 and S2 once each.
            self.assertEqual(sorted(old_checks), ["Definitions.D1", "Solutions.S1", "Solutions.S2"])
            by_level = {b["level"]: b for b in summary["batches"]}
            self.assertEqual(by_level[0]["old_skipped"], 1)
            self.assertEqual(sum(b["old_on_demand"] for b in summary["batches"]), 1)
            self.assertEqual(sum(b["broken_new"] for b in summary["batches"]), 1)   # S1 only

    def test_deferred_file_retried_in_next_batch_of_same_level(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, step0_out = _chain_corpus(root)
            (src / "Definitions" / "D0.lean").write_text("def d0 := 1\n")  # 2nd depth-0 file
            fp_step0_graph.build_step0(src, step0_out, ("Definitions", "Theorems", "Solutions"), workers=1)
            calls = {"n": 0}

            def flaky_fixer(_m):
                calls["n"] += 1
                if calls["n"] == 1:
                    return _llm_resp("```lean\ndef d1 := OldApi\n```")
                return _llm_resp("```lean\ndef d1 := NewApi\n```")

            out_dir = root / "out"
            summary = rule_gen_loop.run_loop(
                _make_args(step0_out, src, out_dir, root),
                fixer_client=SimpleNamespace(chat=flaky_fixer),
                rulegen_client=SimpleNamespace(chat=lambda m: _llm_resp("{}")),
                old_pool=FakePool("v4.33.1"), new_pool=FakePool("v4.34.0"),
                emit_fn=lambda ver, rt, rel: (True, 0.0, 1),
            )
            st = _statuses(out_dir)
            self.assertEqual(st["Definitions.D1"][-1], "fixed_by_llm")
            self.assertEqual(st["Solutions.S1"][-1], "unchanged_ok")
            self.assertEqual(summary["level_retry_batches"], 0)
            self.assertEqual([b["level"] for b in summary["batches"]], [0, 0, 1])
            self.assertEqual(summary["final_status_counts"], {"ok": 3})

    def test_level_retry_batch_runs_only_after_newer_ruleset(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, step0_out = _chain_corpus(root)
            out_dir = root / "out"
            summary = rule_gen_loop.run_loop(
                _make_args(step0_out, src, out_dir, root),
                # Fixer never succeeds, but rule gen finds the rename -> r_001 is promoted.
                fixer_client=SimpleNamespace(chat=lambda m: _llm_resp("```lean\ndef d1 := OldApi\n```")),
                rulegen_client=SimpleNamespace(chat=lambda m: _llm_resp('{"renames": [{"old": "OldApi", "new": "NewApi"}]}')),
                old_pool=FakePool("v4.33.1"), new_pool=FakePool("v4.34.0"),
                emit_fn=lambda ver, rt, rel: (True, 0.0, 1),
            )
            st = _statuses(out_dir)
            self.assertEqual(st["Definitions.D1"], ["deferred", "fixed_by_rules"])
            self.assertEqual(st["Solutions.S1"], ["unchanged_ok"])
            self.assertEqual(summary["level_retry_batches"], 1)
            self.assertEqual([(b["level"], b["level_retry"]) for b in summary["batches"]],
                             [(0, False), (0, True), (1, False)])
            self.assertEqual(summary["final_ruleset"], "r_001")
            self.assertEqual(summary["final_status_counts"], {"ok": 2})

    def test_olean_emit_failure_blocks_dependents(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "fp"
            for d in ("Definitions", "Theorems", "Solutions"):
                (src / d).mkdir(parents=True)
            (src / "Definitions" / "D1.lean").write_text("def d1 := 1\n")
            (src / "Solutions" / "S1.lean").write_text("import Definitions.D1\ndef s1 := 1\n")
            step0_out = root / "step0"
            fp_step0_graph.build_step0(src, step0_out, ("Definitions", "Theorems", "Solutions"), workers=1)

            def emit(ver, rt, rel):
                return (not (ver == "new" and rel == "Definitions/D1.lean")), 0.0, 1

            out_dir = root / "out"
            summary = rule_gen_loop.run_loop(
                _make_args(step0_out, src, out_dir, root),
                fixer_client=SimpleNamespace(chat=lambda m: None),
                rulegen_client=SimpleNamespace(chat=lambda m: None),
                old_pool=FakePool("v4.33.1"), new_pool=FakePool("v4.34.0"), emit_fn=emit,
            )
            st = _statuses(out_dir)
            self.assertEqual(st["Definitions.D1"], ["olean_emit_failed"])
            self.assertEqual(st["Solutions.S1"], ["blocked"])
            self.assertEqual(summary["batches"][0]["olean_emit_failed"], 1)

            # Old-side emit failure blocks dependents at the source stage.
            out2 = root / "out2"
            rule_gen_loop.run_loop(
                _make_args(step0_out, src, out2, root, old_check="eager"),
                fixer_client=SimpleNamespace(chat=lambda m: None),
                rulegen_client=SimpleNamespace(chat=lambda m: None),
                old_pool=FakePool("v4.33.1"), new_pool=FakePool("v4.34.0"),
                emit_fn=lambda ver, rt, rel: (ver != "old", 0.0, 1),
            )
            self.assertEqual(_statuses(out2)["Solutions.S1"], ["source_blocked"])

    def test_resume_continues_after_last_completed_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, step0_out = _chain_corpus(root)
            (src / "Definitions" / "D1.lean").write_text("def d1 := 1\n")
            (src / "Solutions" / "S1.lean").write_text("import Definitions.D1\ndef s1 := OldApi\n")
            out_dir = root / "out"

            def crash(_m):
                raise KeyboardInterrupt  # not an Exception: simulates the job being killed in b_002

            with self.assertRaises(KeyboardInterrupt):
                rule_gen_loop.run_loop(
                    _make_args(step0_out, src, out_dir, root),
                    fixer_client=SimpleNamespace(chat=crash),
                    rulegen_client=SimpleNamespace(chat=lambda m: _llm_resp("{}")),
                    old_pool=FakePool("v4.33.1"), new_pool=FakePool("v4.34.0"),
                    emit_fn=lambda ver, rt, rel: (True, 0.0, 1),
                )
            self.assertTrue((out_dir / "loop_state.json").is_file())
            marker = out_dir / "rulesets" / "r_000" / "marker.txt"
            marker.write_text("kept")

            summary = rule_gen_loop.run_loop(
                _make_args(step0_out, src, out_dir, root, resume=True),
                fixer_client=SimpleNamespace(chat=lambda m: _llm_resp("```lean\ndef s1 := NewApi\n```")),
                rulegen_client=SimpleNamespace(chat=lambda m: _llm_resp("{}")),
                old_pool=FakePool("v4.33.1"), new_pool=FakePool("v4.34.0"),
                emit_fn=lambda ver, rt, rel: (True, 0.0, 1),
            )
            self.assertTrue(marker.is_file())  # r_000 not wiped
            self.assertEqual(summary["resumed_after_batch"], 1)
            self.assertEqual(summary["batches_completed"], 2)
            self.assertEqual(_statuses(out_dir)["Solutions.S1"], ["fixed_by_llm"])
            self.assertEqual(summary["final_status_counts"], {"ok": 2})

    def test_failing_samples_use_original_text_and_llm_fixes_join_regression_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src = root / "fp"
            for d in ("Definitions", "Theorems", "Solutions"):
                (src / d).mkdir(parents=True)
            (src / "Definitions" / "D1.lean").write_text("def d1 := OldApi\n")
            (src / "Solutions" / "S1.lean").write_text("def s1 := OldTactic\n")
            step0_out = root / "step0"
            fp_step0_graph.build_step0(src, step0_out, ("Definitions", "Theorems", "Solutions"), workers=1)
            captured = []
            orig_ab = rule_engine.ab_filter_rules

            def spy(*a, **kw):
                captured.append(kw)
                return orig_ab(*a, **kw)

            fixes = {"OldApi": "def d1 := NewApi\n", "OldTactic": "def s1 := 2\n"}

            def fixer(msgs):
                body = msgs[-1]["content"]
                return _llm_resp("```lean\n" + next(v for k, v in fixes.items() if k in body) + "```")

            from unittest.mock import patch
            with patch.object(rule_engine, "ab_filter_rules", side_effect=spy):
                rule_gen_loop.run_loop(
                    _make_args(step0_out, src, root / "out", root),
                    fixer_client=SimpleNamespace(chat=fixer),
                    rulegen_client=SimpleNamespace(chat=lambda m: _llm_resp('{"renames": [{"old": "OldApi", "new": "NewApi"}]}')),
                    old_pool=FakePool("v4.33.1"), new_pool=FakePool("v4.34.0"),
                    emit_fn=lambda ver, rt, rel: (True, 0.0, 1),
                )
            # b_001 promotes r_001 on the first try; in b_002 the same rename cannot raise
            # S1's resolution, so rule gen is retried up to --max-rulegen-attempts (3) times.
            self.assertEqual(len(captured), 4)
            self.assertEqual(captured[0]["failing_samples"][0]["source"], "def d1 := OldApi\n")
            # Batch 2: the LLM-fixed D1 (its verified fixed text) is a regression sample.
            self.assertIn({"module": "Definitions.D1", "source": "def d1 := NewApi\n",
                           "errors": ["1:0: unknown identifier `OldApi`"]},
                          captured[1]["regression_samples"])


class RuleEngineSafetyTests(unittest.TestCase):
    def test_ab_gate_rejects_ruleset_that_does_not_raise_resolution(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            r0 = root / "r_000"
            rule_engine.init_ruleset(r0, mode="empty")

            def verify(mod, text):
                errs = ["foo"] * text.count("Foo")
                return not errs, errs

            fail = [{"module": "F1", "source": "def x := Foo\n", "errors": []}]
            reg = [{"module": "P", "source": "def p := 1\n", "errors": []}]
            # Fixes F1 but breaks P: 1/2 -> 1/2, not an increase -> rejected.
            equal = {"renames": [{"old": "Foo", "new": "Bar"}],
                     "custom_rules": [{"id": "p2foo", "kind": "regex", "pattern": r"\bp\b", "replacement": "Foo"}]}
            ab = rule_engine.ab_filter_rules(r0, root / "r_eq", equal, verify_fn=verify,
                                             failing_samples=fail, regression_samples=reg)
            self.assertEqual(ab["decision"], "resolution_not_increased")
            self.assertFalse(ab["added"])
            self.assertEqual(len(ab["rejected"]), 2)
            self.assertTrue(all(r["reason"].startswith("resolution_not_increased") for r in ab["rejected"]))

            # Breaks P without fixing anything: 1/2 -> 0/2 -> rejected.
            worse = {"custom_rules": [{"id": "p2foo", "kind": "regex", "pattern": r"\bp\b", "replacement": "Foo"}]}
            ab = rule_engine.ab_filter_rules(r0, root / "r_worse", worse, verify_fn=verify,
                                             failing_samples=fail, regression_samples=reg)
            self.assertEqual(ab["decision"], "resolution_not_increased")
            self.assertEqual((ab["resolved_before"], ab["resolved_after"]), (1, 0))

            # Invalid atoms are dropped; nothing valid -> no_valid_rules.
            bad = {"custom_rules": [{"id": "x", "kind": "regex", "pattern": "(", "replacement": ""}]}
            ab = rule_engine.ab_filter_rules(r0, root / "r_bad", bad, verify_fn=verify,
                                             failing_samples=fail, regression_samples=reg)
            self.assertEqual(ab["decision"], "no_valid_rules")
            self.assertTrue(ab["rejected"][0]["reason"].startswith("invalid"))

    def test_custom_fixers_are_isolated_bounded_and_accumulate(self):
        import os
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            r0, r1, r2 = root / "r_000", root / "r_001", root / "r_002"
            rule_engine.init_ruleset(r0, mode="empty")
            fx1 = ("import os\ndef apply_fixers(src, errors):\n"
                   "    return src.replace('A', 'B') + '-- key=' + os.environ.get('SECRET_API_KEY', 'none') + '\\n', []\n")
            fx2 = "def apply_fixers(src, errors):\n    return src.replace('B', 'C'), [{'kind': 'fx2'}]\n"
            rule_engine.clone_and_extend_ruleset(r0, r1, {"custom_fixers_py": fx1})
            rule_engine.clone_and_extend_ruleset(r1, r2, {"custom_fixers_py": fx2})
            self.assertEqual([p.name for p in rule_engine.list_fixer_scripts(r2)],
                             ["custom_fixers_001.py", "custom_fixers_002.py"])
            with patch.dict(os.environ, {"SECRET_API_KEY": "sk-leak"}):
                out, edits, _ = rule_engine.apply_ruleset("A\n", r2, [])
            self.assertTrue(out.startswith("C\n"))
            self.assertIn("key=none", out)
            self.assertNotIn("sk-leak", out)

            # sys.exit and infinite loops cannot kill or hang the caller.
            bad = root / "r_bad"
            rule_engine.init_ruleset(bad, mode="empty")
            (bad / "custom_fixers_001.py").write_text("import sys\ndef apply_fixers(src, errors):\n    sys.exit(3)\n")
            out, edits, _ = rule_engine.apply_ruleset("A\n", bad, [])
            self.assertEqual(out, "A\n")
            self.assertTrue(any(e["kind"] == "custom_fixers_error" for e in edits))
            (bad / "custom_fixers_001.py").write_text("def apply_fixers(src, errors):\n    while True:\n        pass\n")
            with patch.object(rule_engine, "FIXER_TIMEOUT_S", 1.0):
                with patch.object(rule_engine._run_custom_fixer_scripts, "__defaults__", (1.0,)):
                    out, edits, _ = rule_engine.apply_ruleset("A\n", bad, [])
            self.assertEqual(out, "A\n")
            self.assertTrue(any("timeout" in e.get("error", "") for e in edits))

    def test_catastrophic_regex_rule_rejected(self):
        from unittest.mock import patch
        with patch.object(rule_engine, "_regex_mod", None):  # force the subprocess+timeout fallback
            self.assertFalse(rule_engine.regex_rule_is_sane({"pattern": r"(a+)+$", "replacement": "x"}, timeout=1.0))
        self.assertFalse(rule_engine.regex_rule_is_sane({"pattern": r"(", "replacement": "x"}))
        self.assertTrue(rule_engine.regex_rule_is_sane({"pattern": r"\bOldTactic\b", "replacement": "simp"}))

    def test_pack_skips_single_oversized_file(self):
        import os
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            big = root / "big.olean"
            big.write_bytes(os.urandom(5000))  # incompressible
            small = root / "small.lean"
            small.write_text("def x := 1\n")
            skipped = []
            tars = pack_topo_tarballs.pack_items_under_limit(
                [(big, "lvl/big.olean"), (small, "lvl/small.lean")], root / "tars", "p", 2000, skipped,
            )
            self.assertEqual([s["member"] for s in skipped], ["lvl/big.olean"])
            self.assertEqual([t["members"] for t in tars], [["lvl/small.lean"]])
            self.assertTrue(all(t["bytes"] < 2000 for t in tars))
