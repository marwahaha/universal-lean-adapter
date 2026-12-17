"""scripts/rule_lab.py: buckets of broken files -> verified rules; and the --no-llm streamer feeding it."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))
import fp_step0_graph  # noqa: E402
import rule_engine  # noqa: E402
import rule_gen_loop  # noqa: E402
import rule_lab  # noqa: E402
from test_rule_gen_pipeline import FakePool, _llm_resp, _make_args, _statuses  # noqa: E402


class LabPool:
    """v4.34 stand-in: `OldApi` and `Wrong` are unknown, `Weird` can't be fixed by rules."""

    def __init__(self):
        self.calls = []

    def check_detailed(self, module, text, *, timeout=900, **kw):
        self.calls.append(module)
        errs = [f"1:9: unknown identifier `{w}`" for w in ("OldApi", "Wrong") if w in text]
        if "Weird" in text:
            errs.append("2:0: type mismatch: weird `x`")
        return {"ok": not errs, "errors": errs, "kernel_wall_s": 0.0, "lean_calls": 1, "heartbeats": 0}

    def close(self):
        pass


class ScriptedLLM:
    def __init__(self, replies):
        self.replies, self.prompts = list(replies), []

    def chat(self, msgs):
        self.prompts.append(msgs)
        return _llm_resp(self.replies.pop(0) if self.replies else "{}")


def _lab_setup(root: Path):
    run, src = root / "run", root / "src"
    rule_engine.init_ruleset(run / "rulesets" / "r_000")
    files = {"A": "def a := OldApi\n", "B": "def b := OldApi + 1\n", "C": "def c := 1\nWeird\n"}
    lines = []
    for name, text in files.items():
        (src / "D").mkdir(parents=True, exist_ok=True)
        (src / "D" / f"{name}.lean").write_text(text)
        errs = LabPool().check_detailed(name, text)["errors"]
        lines.append(json.dumps({"module": f"D.{name}", "path": f"D/{name}.lean", "errors": errs,
                                 "errors_original": errs}))
    (run / "broken.jsonl").write_text("\n".join(lines) + "\n")
    args = SimpleNamespace(run_dir=run, src=src, sqsh_prefix="", new_ws=root, lab=None, from_v="v4.33.1",
                           to_v="v4.34.0", bucket_size=3, rounds=3, groups_per_round=5, attempts=2, watch=False,
                           flush=False, poll=0.1, timeout=60, jobs=2)
    return run, args


class RuleLabTest(unittest.TestCase):
    def test_error_keys_keep_missing_names_and_blank_other_details(self):
        self.assertEqual(rule_lab.error_key("3:4: unknown identifier `Foo.bar`"), "unknown identifier `Foo.bar`")
        self.assertEqual(rule_lab.error_key("3:4: type mismatch `h`\n  more"), "type mismatch _")
        self.assertEqual(rule_lab.missing_name("unknown identifier `Foo.bar`"), "Foo.bar")
        self.assertEqual(rule_lab.error_line("12:0: x"), 12)
        # Lean 4.34 capitalizes: still grouped by the missing name.
        self.assertEqual(rule_lab.error_key("1:2: Unknown constant `A.b`"), "Unknown constant `A.b`")
        self.assertEqual(rule_lab.missing_name("Unknown identifier `A.b`"), "A.b")

    def test_rules_that_delete_declarations_or_add_sorry_are_rejected_without_compiling(self):
        with tempfile.TemporaryDirectory() as td:
            run, args = _lab_setup(Path(td))
            llm = ScriptedLLM([
                '{"custom_rules": [{"id": "drop_b", "kind": "regex", "pattern": "def b := OldApi \\\\+ 1\\\\n", '
                '"replacement": ""}]}',                                                     # deletes b
                '{"custom_rules": [{"id": "sorry", "kind": "regex", "pattern": "OldApi", "replacement": "sorry"}]}',
                '{"renames": [{"old": "OldApi", "new": "NewApi"}]}',
            ])
            pool = LabPool()
            rule_lab.Lab(args, pool=pool, client=llm).run()
            rows = [json.loads(l) for l in (run / "lab" / "attempts.jsonl").read_text().splitlines()]
            self.assertEqual([r["decision"] for r in rows[:3]], ["unsafe", "unsafe", "kept"])
            self.assertIn("removes or renames declaration(s) b", rows[0]["unsafe"][0])
            self.assertIn("adds sorry", rows[1]["unsafe"][0])
            self.assertIn("keep every declaration", llm.prompts[1][-1]["content"])
            self.assertEqual(pool.calls.count("D.B"), 1)          # only the kept rename was compiled

    def test_bucket_gets_verified_rules_and_bad_proposals_are_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            run, args = _lab_setup(Path(td))
            llm = ScriptedLLM([
                '{"renames": [{"old": "OldApi", "new": "Wrong"}]}',      # swaps one error for another
                '{"renames": [{"old": "OldApi", "new": "NewApi"}]}',     # fixes A and B
                "{}",                                                    # Weird: no general rule
            ])
            pool = LabPool()
            lab = rule_lab.Lab(args, pool=pool, client=llm)
            done = lab.run()
            self.assertEqual(len(done), 1)
            self.assertEqual((done[0]["files"], done[0]["compiled_before"], done[0]["compiled_after"]), (3, 0, 2))
            cur = run / "lab" / "current"
            self.assertEqual((cur / "VERSION").read_text().strip(), "l_001")
            self.assertIn('"NewApi"', (cur / "renames.jsonl").read_text())
            rows = [json.loads(l) for l in (run / "lab" / "attempts.jsonl").read_text().splitlines()]
            self.assertEqual([r["decision"] for r in rows], ["rejected", "kept", "no_rule"])
            self.assertEqual((rows[0]["errors_removed"], rows[0]["errors_added"]), (2, 2))
            self.assertIn("NOT kept", llm.prompts[1][-1]["content"])             # feedback on attempt 2
            self.assertIn("unknown identifier `OldApi`", llm.prompts[0][1]["content"])
            self.assertNotIn("D.C", pool.calls)                                   # rules never touched C
            # The bucket is taken: nothing left to do.
            self.assertEqual(rule_lab.Lab(args, pool=pool, client=ScriptedLLM([])).run(), [])

    def test_sources_inside_a_mounted_image_subdirectory_and_unreadable_buckets(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            run, args = _lab_setup(root)
            # As in the Slurm job: --src is the image mount, the corpus sits in envs/<commit>/.
            mount = root / "mount"
            corpus = mount / "envs" / "0df444a" / "Definitions"
            corpus.mkdir(parents=True)
            (corpus / "A.lean").write_text("def a := OldApi\n")
            errs = ["1:9: unknown identifier `OldApi`"]
            (run / "broken.jsonl").write_text(json.dumps({"module": "Definitions.A", "path": "Definitions/A.lean",
                                                          "errors": errs, "errors_original": errs}) + "\n")
            args.src, args.bucket_size = mount, 1
            llm = ScriptedLLM(['{"renames": [{"old": "OldApi", "new": "NewApi"}]}'])
            done = rule_lab.Lab(args, pool=LabPool(), client=llm).run()
            self.assertEqual(done[0]["compiled_after"], 1)
            # A bucket none of whose files can be read stops the lab instead of being dropped silently.
            with (run / "broken.jsonl").open("a") as fh:
                fh.write(json.dumps({"module": "Definitions.Gone", "path": "Definitions/Gone.lean",
                                     "errors": errs}) + "\n")
            with self.assertRaises(RuntimeError):
                rule_lab.Lab(args, pool=LabPool(), client=ScriptedLLM([])).run()

    def test_smaller_bucket_waits_unless_flushed(self):
        with tempfile.TemporaryDirectory() as td:
            run, args = _lab_setup(Path(td))
            args.bucket_size = 5
            self.assertEqual(rule_lab.Lab(args, pool=LabPool(), client=ScriptedLLM([])).run(), [])
            args.flush = True
            self.assertEqual(len(rule_lab.Lab(args, pool=LabPool(), client=ScriptedLLM([])).run()), 1)


class StreamerTest(unittest.TestCase):
    def test_no_llm_pass_records_broken_files_and_picks_up_new_rulesets(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "fp"
            for d in ("Definitions", "Theorems", "Solutions"):
                (src / d).mkdir(parents=True)
            (src / "Definitions" / "D1.lean").write_text("def d1 := OldApi\n")
            (src / "Definitions" / "D2.lean").write_text("def d2 := OldApi\n")
            (src / "Solutions" / "S1.lean").write_text("import Definitions.D1\ndef s1 := 1\n")
            step0 = root / "step0"
            fp_step0_graph.build_step0(src, step0, ("Definitions", "Theorems", "Solutions"), workers=1)
            watch = root / "lab" / "current"

            class PublishingPool(FakePool):
                """Publishes a lab ruleset while D1 is checked, i.e. between batch 1 and batch 2."""
                def check_detailed(self, module, text, **kw):
                    if module == "Definitions.D1" and not watch.exists():
                        rule_engine.clone_and_extend_ruleset(
                            root / "out" / "rulesets" / "r_000", watch,
                            {"renames": [{"old": "OldApi", "new": "NewApi"}]})
                        (watch / "VERSION").write_text("l_001\n")
                    return super().check_detailed(module, text, **kw)

            def no_llm(_m):
                raise AssertionError("the LLM must not be called with --no-llm")

            out = root / "out"
            summary = rule_gen_loop.run_loop(
                _make_args(step0, src, out, root, llm=False, watch_ruleset=watch),
                fixer_client=SimpleNamespace(chat=no_llm), rulegen_client=SimpleNamespace(chat=no_llm),
                old_pool=PublishingPool("v4.33.1"), new_pool=PublishingPool("v4.34.0"),
                emit_fn=lambda ver, rt, rel: (True, 0.0, 1),
            )
            st = _statuses(out)
            self.assertEqual(st["Definitions.D2"], ["fixed_by_rules"])            # with the picked-up r_001
            # Level 0 closes after r_001 arrived: D1 is re-checked before level 1, so S1 is not blocked.
            self.assertEqual(st["Definitions.D1"], ["needs_fix", "fixed_by_rules"])
            self.assertEqual(st["Solutions.S1"], ["unchanged_ok"])
            self.assertTrue(summary["batches"][2]["recheck"])
            broken = [json.loads(l) for l in (out / "broken.jsonl").read_text().splitlines()]
            self.assertEqual([b["module"] for b in broken], ["Definitions.D1"])
            self.assertIn("unknown identifier `OldApi`", broken[0]["errors_original"][0])
            self.assertEqual(summary["batches"][0]["needs_fix"], 1)
            self.assertEqual(summary["final_status_counts"], {"ok": 3})
            self.assertEqual(json.loads((out / "loop_state.json").read_text())["watched_version"], "l_001")
            self.assertFalse((out / "rulesets" / "r_001" / "VERSION").exists())

    def test_recheck_unblocks_dependents_and_skips_files_the_rules_do_not_change(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "fp"
            for d in ("Definitions", "Theorems", "Solutions"):
                (src / d).mkdir(parents=True)
            (src / "Definitions" / "D1.lean").write_text("def d1 := OldApi\n")
            (src / "Definitions" / "D2.lean").write_text("def d2 := 2\n")
            (src / "Definitions" / "D3.lean").write_text("def d3 := OldTactic\n")     # no rule fixes this
            (src / "Solutions" / "S1.lean").write_text("import Definitions.D1\ndef s1 := 1\n")
            (src / "Solutions" / "S3.lean").write_text("import Definitions.D2\ndef s3 := 3\n")
            step0 = root / "step0"
            fp_step0_graph.build_step0(src, step0, ("Definitions", "Theorems", "Solutions"), workers=1)
            watch = root / "lab" / "current"
            calls = []

            class PublishingPool(FakePool):
                """The lab's ruleset arrives while level 1 runs, after S1 was blocked."""
                def check_detailed(self, module, text, **kw):
                    if self.version == "v4.34.0":
                        calls.append(module)
                    if module == "Solutions.S3" and not watch.exists():
                        rule_engine.clone_and_extend_ruleset(
                            root / "out" / "rulesets" / "r_000", watch,
                            {"renames": [{"old": "OldApi", "new": "NewApi"}]})
                        (watch / "VERSION").write_text("l_001\n")
                    return super().check_detailed(module, text, **kw)

            out = root / "out"
            summary = rule_gen_loop.run_loop(
                _make_args(step0, src, out, root, llm=False, watch_ruleset=watch, batch_base_size=10,
                           max_batch_size=10),
                fixer_client=None, rulegen_client=None,
                old_pool=PublishingPool("v4.33.1"), new_pool=PublishingPool("v4.34.0"),
                emit_fn=lambda ver, rt, rel: (True, 0.0, 1),
            )
            st = _statuses(out)
            self.assertEqual(st["Definitions.D1"], ["needs_fix", "fixed_by_rules"])
            self.assertEqual(st["Solutions.S1"], ["blocked", "unchanged_ok"])        # re-checked after D1
            self.assertEqual(st["Definitions.D3"], ["needs_fix", "needs_fix"])
            self.assertEqual(calls.count("Definitions.D3"), 1)                       # skipped: rules leave it as is
            self.assertEqual([b["recheck"] for b in summary["batches"]], [False, False, True, True])
            self.assertEqual(summary["batches"][2]["recheck_skipped"], 1)
            self.assertEqual(summary["final_status_counts"], {"ok": 4, "needs_fix": 1})
            st_file = json.loads((out / "loop_state.json").read_text())
            self.assertEqual((st_file["recheck_pending"], st_file["recheck_queue"]), ({}, []))

    def test_streamer_ignores_rule_output_that_adds_sorry(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "fp"
            for d in ("Definitions", "Theorems", "Solutions"):
                (src / d).mkdir(parents=True)
            (src / "Definitions" / "D1.lean").write_text("def d1 := OldApi\n")
            step0 = root / "step0"
            fp_step0_graph.build_step0(src, step0, ("Definitions", "Theorems", "Solutions"), workers=1)
            bad = root / "bad_rules"
            rule_engine.init_ruleset(bad)
            (bad / "custom_rules.jsonl").write_text(json.dumps(
                {"id": "cheat", "kind": "regex", "pattern": "OldApi", "replacement": "sorry"}) + "\n")
            out = root / "out"
            rule_gen_loop.run_loop(
                _make_args(step0, src, out, root, llm=False, adopt_ruleset=bad), fixer_client=None,
                rulegen_client=None, old_pool=FakePool("v4.33.1"), new_pool=FakePool("v4.34.0"),
                emit_fn=lambda ver, rt, rel: (True, 0.0, 1),
            )
            # FakePool would accept the sorry; the end-of-run re-check sees the same rule output and skips it.
            self.assertEqual(_statuses(out)["Definitions.D1"], ["needs_fix", "needs_fix"])
            rec = json.loads((out / "batches" / "b_001" / "step2_logs.jsonl").read_text().splitlines()[0])
            self.assertEqual(rec["rules_rejected"], "adds sorry")
            again = json.loads((out / "batches" / "b_002" / "step2_logs.jsonl").read_text().splitlines()[0])
            self.assertEqual(again["recheck"], "rules_unchanged")

    def test_streamer_drops_rule_output_that_changes_statements_or_removes_declarations(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "fp"
            for d in ("Definitions", "Theorems", "Solutions"):
                (src / d).mkdir(parents=True)
            # S: the rules add a hypothesis; R: they delete a declaration; P: they only touch a proof.
            (src / "Definitions" / "S.lean").write_text("theorem s (n : Nat) : n = n := OldApi\n")
            (src / "Definitions" / "R.lean").write_text("theorem dup : True := OldApi\ntheorem r : True := trivial\n")
            (src / "Definitions" / "P.lean").write_text("theorem p : True := OldApi\n")
            step0 = root / "step0"
            fp_step0_graph.build_step0(src, step0, ("Definitions", "Theorems", "Solutions"), workers=1)
            bad = root / "bad_rules"
            rule_engine.init_ruleset(bad)
            rules = [
                {"id": "add_hyp", "kind": "regex", "pattern": r"\(n : Nat\)", "replacement": "(n : Nat) (h : 0 < n)"},
                {"id": "drop_dup", "kind": "regex", "pattern": r"theorem dup[^\n]*\n", "replacement": ""},
                {"id": "proof", "kind": "regex", "pattern": "OldApi", "replacement": "rfl"},
            ]
            (bad / "custom_rules.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rules))
            out = root / "out"
            rule_gen_loop.run_loop(
                _make_args(step0, src, out, root, llm=False, adopt_ruleset=bad), fixer_client=None,
                rulegen_client=None, old_pool=FakePool("v4.33.1"), new_pool=FakePool("v4.34.0"),
                emit_fn=lambda ver, rt, rel: (True, 0.0, 1),
            )
            st = _statuses(out)
            self.assertEqual(st["Definitions.P"], ["fixed_by_rules"])
            self.assertEqual(st["Definitions.S"][0], "needs_fix")
            self.assertEqual(st["Definitions.R"][0], "needs_fix")
            recs = {}
            for log in sorted(out.glob("batches/*/step2_logs.jsonl")):
                for r in map(json.loads, log.read_text().splitlines()):
                    recs.setdefault(r["module"], r)          # first pass, not the re-check
            self.assertIn("changes the statement of s", recs["Definitions.S"]["rules_rejected"])
            self.assertIn("removes or renames declaration(s) dup", recs["Definitions.R"]["rules_rejected"])
            self.assertNotIn("rules_rejected", recs["Definitions.P"])
            self.assertFalse((out / "migrated_src" / "Definitions" / "S.lean").exists())

    def test_audit_published_flags_a_weakened_statement_and_its_dependents(self):
        import contextlib, io
        import audit_published
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "fp"
            for d in ("Definitions", "Theorems", "Solutions"):
                (src / d).mkdir(parents=True)
            (src / "Definitions" / "P.lean").write_text("theorem p (n : Nat) : n = n := OldApi\n")
            (src / "Definitions" / "Q.lean").write_text("theorem q : True := OldApi\n")
            (src / "Solutions" / "U.lean").write_text("import Definitions.P\ntheorem u : True := trivial\n")
            step0 = root / "step0"
            fp_step0_graph.build_step0(src, step0, ("Definitions", "Theorems", "Solutions"), workers=1)
            rs = root / "rs"
            rule_engine.init_ruleset(rs)
            (rs / "custom_rules.jsonl").write_text(json.dumps(
                {"id": "proof", "kind": "regex", "pattern": "OldApi", "replacement": "rfl"}) + "\n")
            out = root / "out"
            rule_gen_loop.run_loop(
                _make_args(step0, src, out, root, llm=False, adopt_ruleset=rs), fixer_client=None,
                rulegen_client=None, old_pool=FakePool("v4.33.1"), new_pool=FakePool("v4.34.0"),
                emit_fn=lambda ver, rt, rel: (True, 0.0, 1),
            )
            # what an unguarded rule did in a real run: published with an extra hypothesis
            pub = out / "migrated_src" / "Definitions" / "P.lean"
            pub.write_text(pub.read_text().replace("(n : Nat)", "(n : Nat) (h : 0 < n)"))
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                audit_published.main(["--run-dir", str(out), "--src", str(src), "--diff-out", str(root / "d.txt")])
            text = buf.getvalue()
            self.assertIn("FLAG Definitions.P", text)
            self.assertIn("changes the statement of p", text)
            self.assertIn("published files importing it: 1 (Solutions.U)", text)
            self.assertNotIn("FLAG Definitions.Q", text)
            self.assertIn("audited 2 changed published files", text)
            self.assertIn("+theorem p (n : Nat) (h : 0 < n)", (root / "d.txt").read_text())

    def test_no_recheck_keeps_needs_fix_final(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "fp"
            for d in ("Definitions", "Theorems", "Solutions"):
                (src / d).mkdir(parents=True)
            (src / "Definitions" / "D1.lean").write_text("def d1 := OldApi\n")
            step0 = root / "step0"
            fp_step0_graph.build_step0(src, step0, ("Definitions", "Theorems", "Solutions"), workers=1)
            out = root / "out"
            rule_gen_loop.run_loop(
                _make_args(step0, src, out, root, llm=False, recheck=False,
                           adopt_ruleset=None), fixer_client=None, rulegen_client=None,
                old_pool=FakePool("v4.33.1"), new_pool=FakePool("v4.34.0"),
                emit_fn=lambda ver, rt, rel: (True, 0.0, 1),
            )
            self.assertEqual(_statuses(out)["Definitions.D1"], ["needs_fix"])


if __name__ == "__main__":
    unittest.main()
