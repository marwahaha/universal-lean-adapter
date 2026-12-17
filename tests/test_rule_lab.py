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
            # an unreadable corpus is a setup error, not a list of flagged files
            err = io.StringIO()
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                rc = audit_published.main(["--run-dir", str(out), "--src", str(root / "missing")])
            self.assertEqual(rc, 1)
            (src / "Definitions" / "Q.lean").unlink()
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = audit_published.main(["--run-dir", str(out), "--src", str(src)])
            self.assertEqual(rc, 1)
            self.assertIn("NOT AUDITED: 1 file(s)", buf.getvalue())
            self.assertIn("flagged 1", buf.getvalue())

    def test_a_copy_of_a_library_lemma_may_go_only_when_lean_reports_the_clash(self):
        src = ("-- Lean 4.33.1 equivalents\nprivate theorem ite_eq_left (h : p) : True := trivial\n"
               "theorem _root_.Foo.bar : True := trivial\ntheorem main (n : Nat) : n = n := rfl\n")
        gone = src.replace("private theorem ite_eq_left (h : p) : True := trivial\n", "") \
                  .replace("_root_.Foo.bar", "_root_.Foo.bar_compat_old")
        clash = ["5:0: a non-private declaration `ite_eq_left` has already been declared",
                 "6:0: `Foo.bar` has already been declared"]
        self.assertEqual(rule_engine.rewrite_problems(src, src, gone, clash), [])
        self.assertIn("removes or renames declaration(s)", rule_engine.rewrite_problems(src, src, gone, [])[0])
        self.assertIn("removes or renames declaration(s)", rule_engine.rewrite_problems(src, src, gone, clash[:1])[0])
        # the clash never licenses a statement change or deleting another declaration
        weaker = gone.replace("(n : Nat)", "(n : Nat) (h : 0 < n)")
        self.assertEqual(rule_engine.rewrite_problems(src, src, weaker, clash), ["changes the statement of main"])
        no_main = gone.replace("theorem main (n : Nat) : n = n := rfl\n", "")
        self.assertEqual(rule_engine.rewrite_problems(src, src, no_main, clash),
                         ["removes or renames declaration(s) main"])
        self.assertEqual(rule_lab.unsafe_changes(src, gone, allow_statement_changes=False, errors=clash), [])
        self.assertTrue(rule_lab.unsafe_changes(src, gone, allow_statement_changes=False))

    def test_revert_published_unpublishes_a_file_and_its_dependents_and_resume_rechecks(self):
        import contextlib, gzip, io
        import revert_published
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "fp"
            for d in ("Definitions", "Theorems", "Solutions"):
                (src / d).mkdir(parents=True)
            (src / "Definitions" / "P.lean").write_text("theorem p : True := OldApi\n")
            (src / "Definitions" / "Q.lean").write_text("theorem q : True := OldApi\n")
            (src / "Solutions" / "U.lean").write_text("import Definitions.P\ntheorem u : True := trivial\n")
            step0 = root / "step0"
            fp_step0_graph.build_step0(src, step0, ("Definitions", "Theorems", "Solutions"), workers=1)
            rs = root / "rs"
            rule_engine.init_ruleset(rs)
            (rs / "custom_rules.jsonl").write_text(
                json.dumps({"id": "bad", "kind": "regex", "pattern": "p : True := OldApi",
                            "replacement": "p : True := trivial"}) + "\n" +
                json.dumps({"id": "good", "kind": "regex", "pattern": "q : True := OldApi",
                            "replacement": "q : True := trivial"}) + "\n")
            out = root / "out"
            run = lambda **kw: rule_gen_loop.run_loop(  # noqa: E731
                _make_args(step0, src, out, root, llm=False, **kw), fixer_client=None, rulegen_client=None,
                old_pool=FakePool("v4.33.1"), new_pool=FakePool("v4.34.0"), emit_fn=lambda v, rt, rel: (True, 0.0, 1))
            run(adopt_ruleset=rs)
            gs = lambda: {r["module"]: r for r in map(json.loads, gzip.open(out / "graph_status.jsonl.gz", "rt"))}  # noqa: E731
            self.assertEqual({m: r["new_status"] for m, r in gs().items()},
                             {"Definitions.P": "ok", "Definitions.Q": "ok", "Solutions.U": "ok"})
            p_batch = gs()["Definitions.P"]["batch"]

            argv = ["--run-dir", str(out), "--step0-dir", str(step0), "--remove-rules", "bad",
                    "--modules", "Definitions.P", "--force"]
            with contextlib.redirect_stdout(io.StringIO()) as dry:
                revert_published.main(argv)
            self.assertIn("revert: Solutions.U", dry.getvalue())
            self.assertEqual(gs()["Definitions.P"]["new_status"], "ok")          # dry run: nothing changed
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(revert_published.main(argv + ["--apply"]), 0)

            st = json.loads((out / "loop_state.json").read_text())
            self.assertEqual(st["new_status"]["Definitions.P"], "needs_fix")
            self.assertEqual(st["new_status"]["Solutions.U"], "blocked")
            self.assertEqual(st["new_status"]["Definitions.Q"], "ok")
            self.assertFalse((out / "migrated_src" / "Definitions" / "P.lean").exists())
            g = gs()
            self.assertEqual((g["Definitions.P"]["status"], g["Solutions.U"]["status"]), ("needs_fix", "blocked"))
            summ = json.loads((out / "batches" / p_batch / "batch_summary.json").read_text())
            self.assertEqual((summ["fixed_by_rules"], summ["needs_fix"]), (0, 1))
            self.assertEqual(summ["reverted"][0]["module"], "Definitions.P")
            manifests = " ".join(p.read_text() for p in out.glob("releases/*/manifest.json"))
            self.assertNotIn("P.lean", manifests)
            self.assertNotIn("U.lean", manifests)
            self.assertIn("Q.lean", manifests)
            live = (out / "rulesets" / f"r_{st['current_ruleset_idx']:03d}" / "custom_rules.jsonl").read_text()
            self.assertNotIn('"bad"', live)
            self.assertIn('"good"', live)

            run(adopt_ruleset=None, resume=True)        # the queued re-check retries P without the bad rule
            g = gs()
            self.assertEqual({m: r["new_status"] for m, r in g.items()},
                             {"Definitions.P": "needs_fix", "Definitions.Q": "ok", "Solutions.U": "blocked"})
            self.assertGreater(len(_statuses(out)["Definitions.P"]), 1)

    def test_failures_export_and_manual_fixes_end_to_end(self):
        import contextlib, gzip, io
        import accept_manual_fix
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "fp"
            for d in ("Definitions", "Theorems", "Solutions"):
                (src / d).mkdir(parents=True)
            (src / "Definitions" / "P.lean").write_text("theorem p : True := OldApi\n")
            (src / "Definitions" / "R.lean").write_text("theorem r (n : Nat) : n = n := OldApi\n")
            (src / "Definitions" / "Q.lean").write_text("theorem q : True := trivial\n")
            (src / "Solutions" / "U.lean").write_text("import Definitions.P\ntheorem u : True := trivial\n")
            step0 = root / "step0"
            fp_step0_graph.build_step0(src, step0, ("Definitions", "Theorems", "Solutions"), workers=1)
            out = root / "out"
            run = lambda **kw: rule_gen_loop.run_loop(  # noqa: E731
                _make_args(step0, src, out, root, llm=False, **kw), fixer_client=None, rulegen_client=None,
                old_pool=FakePool("v4.33.1"), new_pool=FakePool("v4.34.0"), emit_fn=lambda v, rt, rel: (True, 0.0, 1))
            run()
            index = lambda: [json.loads(l) for l in (out / "failures" / "index.jsonl").read_text().splitlines()]  # noqa: E731
            rows = index()
            self.assertEqual([(r["module"], r["category"], r["blocks"]) for r in rows],
                             [("Definitions.P", "needs_fix", 1), ("Definitions.R", "needs_fix", 0)])
            self.assertIn("unknown identifier `OldApi`", rows[0]["errors"][0])
            self.assertEqual((out / "failures" / "src" / "Definitions" / "P.lean").read_text(),
                             "theorem p : True := OldApi\n")
            self.assertIn("2 file(s)", (out / "failures" / "README.md").read_text())

            contrib = root / "pr" / "contributions"
            (contrib / "Definitions").mkdir(parents=True)
            (contrib / "Definitions" / "P.lean").write_text("theorem p : True := trivial\n")
            (contrib / "Definitions" / "R.lean").write_text("theorem r (n : Nat) : n + 0 = n := rfl\n")
            (contrib / "Definitions" / "Q.lean").write_text("theorem q : True := trivial\n")
            cheat = root / "cheat" / "Definitions"
            cheat.mkdir(parents=True)
            (cheat / "P.lean").write_text("theorem p : True := sorry\n")
            with contextlib.redirect_stdout(io.StringIO()) as o:
                self.assertEqual(accept_manual_fix.main(["--run-dir", str(out), str(cheat.parent)]), 1)
            self.assertIn("REJECT Definitions.P", o.getvalue())
            self.assertIn("adds sorry", o.getvalue())
            with contextlib.redirect_stdout(io.StringIO()) as o:
                self.assertEqual(accept_manual_fix.main(["--run-dir", str(out), str(contrib), "--note", "PR #1"]), 1)
            text = o.getvalue()
            self.assertIn("ACCEPT Definitions.P", text)
            self.assertIn("NEEDS APPROVAL Definitions.R", text)
            self.assertIn("  r:\n    - (n : Nat) : n = n\n    + (n : Nat) : n + 0 = n", text)
            self.assertIn("REJECT Definitions.Q", text)                   # not a failing file
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(accept_manual_fix.main(["--run-dir", str(out), str(contrib / "Definitions" / "R.lean"),
                                                         "--approve-statement-change", "Definitions.R"]), 0)
            queue = [json.loads(l) for l in (out / "manual_fixes.jsonl").read_text().splitlines()]
            self.assertEqual([(q["module"], q["statement_change_approved"]) for q in queue],
                             [("Definitions.P", False), ("Definitions.R", True)])

            run(resume=True)       # picks up the queue: P and R fixed by hand, then U re-checked
            g = {r["module"]: r for r in map(json.loads, gzip.open(out / "graph_status.jsonl.gz", "rt"))}
            self.assertEqual({m: (r["status"], r["new_status"]) for m, r in g.items()}, {
                "Definitions.P": ("fixed_by_human", "ok"), "Definitions.R": ("fixed_by_human", "ok"),
                "Definitions.Q": ("unchanged_ok", "ok"), "Solutions.U": ("unchanged_ok", "ok")})
            self.assertEqual(g["Definitions.P"]["fixed_by"], "human")
            self.assertEqual((out / "migrated_src" / "Definitions" / "P.lean").read_text(), "theorem p : True := trivial\n")
            self.assertEqual(index(), [])
            self.assertFalse((out / "failures" / "src" / "Definitions" / "P.lean").exists())

    def test_streamer_rejects_a_manual_fix_whose_file_changed_after_acceptance(self):
        import contextlib, io
        import accept_manual_fix
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "fp"
            for d in ("Definitions", "Theorems", "Solutions"):
                (src / d).mkdir(parents=True)
            (src / "Definitions" / "P.lean").write_text("theorem p : True := OldApi\n")
            step0 = root / "step0"
            fp_step0_graph.build_step0(src, step0, ("Definitions", "Theorems", "Solutions"), workers=1)
            out = root / "out"
            run = lambda **kw: rule_gen_loop.run_loop(  # noqa: E731
                _make_args(step0, src, out, root, llm=False, **kw), fixer_client=None, rulegen_client=None,
                old_pool=FakePool("v4.33.1"), new_pool=FakePool("v4.34.0"), emit_fn=lambda v, rt, rel: (True, 0.0, 1))
            run()
            fix = root / "Definitions" / "P.lean"
            fix.parent.mkdir()
            fix.write_text("theorem p : True := trivial\n")
            with contextlib.redirect_stdout(io.StringIO()):
                accept_manual_fix.main(["--run-dir", str(out), str(fix)])
            # edited behind the queue's back (e.g. to add a sorry): not the text that was checked
            (out / "manual_fixes" / "Definitions" / "P.lean").write_text("theorem p : True := sorry\n")
            run(resume=True)
            self.assertEqual(_statuses(out)["Definitions.P"][-1], "needs_fix")

    def test_resume_with_other_batch_sizes_replans_only_the_remaining_files(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "fp"
            for d in ("Definitions", "Theorems", "Solutions"):
                (src / d).mkdir(parents=True)
            for i in range(6):
                (src / "Definitions" / f"D{i}.lean").write_text(f"theorem d{i} : True := trivial\n")
            (src / "Solutions" / "S.lean").write_text("import Definitions.D0\ntheorem s : True := trivial\n")
            step0 = root / "step0"
            fp_step0_graph.build_step0(src, step0, ("Definitions", "Theorems", "Solutions"), workers=1)
            out = root / "out"
            run = lambda **kw: rule_gen_loop.run_loop(  # noqa: E731
                _make_args(step0, src, out, root, llm=False, **kw), fixer_client=None, rulegen_client=None,
                old_pool=FakePool("v4.33.1"), new_pool=FakePool("v4.34.0"), emit_fn=lambda v, rt, rel: (True, 0.0, 1))
            run(batch_base_size=1, max_batch_size=1, max_batches=2)          # stopped after 2 of 7 files
            self.assertEqual(sum(len(v) for v in _statuses(out).values()), 2)
            summary = run(batch_base_size=3, max_batch_size=3, resume=True)
            st = _statuses(out)
            self.assertEqual(len(st), 7)
            self.assertTrue(all(v == ["unchanged_ok"] for v in st.values()), st)   # each file exactly once
            self.assertEqual(summary["batches_completed"], 2 + 3)               # 4 level-0 files -> 3+1, then S
            run(batch_base_size=3, max_batch_size=3, resume=True)              # same sizes again: nothing left
            self.assertTrue(all(v == ["unchanged_ok"] for v in _statuses(out).values()))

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
