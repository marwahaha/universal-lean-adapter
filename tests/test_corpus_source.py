import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_rule_gen_pipeline import FakePool, _chain_corpus, _llm_resp, _make_args  # puts scripts/ on sys.path

import corpus_source  # noqa: E402
import fp_step0_graph  # noqa: E402
import hf_push  # noqa: E402
import rule_gen_loop  # noqa: E402

SHA_A = "a" * 40
SHA_B = "b" * 40


def _sidecar(path: Path, sha: str) -> Path:
    path.write_text(json.dumps({"repo": "prove2me/formalpedia", "commit": sha, "commit_date": "2026-12-01T00:00:00Z",
                                "env": "0df444a"}))
    return path


class CorpusSourceTests(unittest.TestCase):
    def test_record_and_find_sidecar_next_to_image(self):
        with tempfile.TemporaryDirectory() as tmp:
            img = Path(tmp) / "envs_0df444a.sqf"
            img.write_bytes(b"hsqs")
            self.assertIsNone(corpus_source.find(img))
            info = corpus_source.record(img, SHA_A, resolve=False)
            self.assertEqual(corpus_source.sidecar_for(img).name, "envs_0df444a.sqf.source.json")
            self.assertEqual(corpus_source.find(img)["commit"], SHA_A)
            self.assertEqual(info["repo"], "prove2me/formalpedia")
            self.assertTrue(corpus_source.tree_url(info).endswith(f"/tree/{SHA_A}/envs/0df444a"))
            with self.assertRaises(ValueError):
                corpus_source.record(img, "0e64be5", resolve=False)      # short SHA needs the API
            with self.assertRaises(ValueError):
                corpus_source.record(img, "not-a-sha", resolve=False)
            with self.assertRaises(FileNotFoundError):
                corpus_source.find(img, Path(tmp) / "missing.json")

    def test_step0_records_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, step0 = _chain_corpus(root)
            stats = fp_step0_graph.build_step0(src, step0, ("Definitions", "Theorems", "Solutions"), workers=1,
                                               source_info=corpus_source.load(_sidecar(root / "s.json", SHA_A)))
            self.assertEqual(stats["formalpedia"]["commit"], SHA_A)
            self.assertEqual(json.loads((step0 / "stats.json").read_text())["formalpedia"]["commit"], SHA_A)
            self.assertIn(f"/tree/{SHA_A}/envs/0df444a", (step0 / "stats.md").read_text())
            # Unknown commit is recorded as such (directory --src has no sidecar).
            stats = fp_step0_graph.build_step0(src, root / "s2", ("Definitions", "Theorems", "Solutions"), workers=1)
            self.assertIsNone(stats["formalpedia"]["commit"])

    def _run(self, root, src, step0, out, **kw):
        return rule_gen_loop.run_loop(
            _make_args(step0, src, out, root, **kw),
            fixer_client=SimpleNamespace(chat=lambda m: _llm_resp("```lean\ndef d1 := NewApi\n```")),
            rulegen_client=SimpleNamespace(chat=lambda m: _llm_resp("{}")),
            old_pool=FakePool("v4.33.1"), new_pool=FakePool("v4.34.0"),
            emit_fn=lambda ver, rt, rel: (True, 0.0, 1))

    def test_loop_refuses_other_commit_and_stamps_batches(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, step0 = _chain_corpus(root)
            fp_step0_graph.build_step0(src, step0, ("Definitions", "Theorems", "Solutions"), workers=1,
                                       source_info=corpus_source.load(_sidecar(root / "a.json", SHA_A)))
            with self.assertRaisesRegex(ValueError, "rerun Step 0"):
                self._run(root, src, step0, root / "out_b", source_info=_sidecar(root / "b.json", SHA_B))
            summary = self._run(root, src, step0, root / "out", source_info=root / "a.json")
            self.assertEqual(summary["formalpedia"]["commit"], SHA_A)
            self.assertTrue(all(b["formalpedia_commit"] == SHA_A for b in summary["batches"]))
            state = json.loads((root / "out" / "loop_state.json").read_text())
            self.assertEqual(state["formalpedia_commit"], SHA_A)
            readme = hf_push.render_readme(root / "out", "me/x", "v4.33.1", "v4.34.0")
            self.assertIn(f"https://github.com/prove2me/formalpedia/tree/{SHA_A}/envs/0df444a", readme)
            # Without source info for --src, the commit comes from Step 0.
            summary = self._run(root, src, step0, root / "out2")
            self.assertEqual(summary["formalpedia"]["commit"], SHA_A)


if __name__ == "__main__":
    unittest.main()
