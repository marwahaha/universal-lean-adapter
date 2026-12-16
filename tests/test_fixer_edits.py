"""scripts/fixer_edits.py: excerpted fixer prompts and search/replace edits."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import fixer_edits  # noqa: E402
import llm_api  # noqa: E402

SRC = "import Mathlib\nopen Nat\n\ntheorem t : 1 = 1 := by\n  simp_old\n\ntheorem u : 2 = 2 := by\n  simp_old\n"


def _edits(*pairs):
    return json.dumps({"edits": [{"search": a, "replace": b} for a, b in pairs]})


class FixerEditsTest(unittest.TestCase):
    def test_apply_edits_needs_exactly_one_match(self):
        new, probs = fixer_edits.apply_edits(SRC, [{"search": "t : 1 = 1 := by\n  simp_old", "replace": "t : 1 = 1 := by\n  simp"}])
        self.assertEqual(probs, [])
        self.assertIn("t : 1 = 1 := by\n  simp\n", new)
        self.assertEqual(new.count("simp_old"), 1)
        # Ambiguous or missing search: nothing is applied, and the problem says why.
        same, probs = fixer_edits.apply_edits(SRC, [{"search": "t : 1 = 1", "replace": "X"},
                                                     {"search": "simp_old", "replace": "simp"}])
        self.assertEqual(same, SRC)
        self.assertIn("occurs 2 times", probs[0])
        _, probs = fixer_edits.apply_edits(SRC, [{"search": "nope", "replace": "x"}])
        self.assertIn("occurs 0 times", probs[0])

    def test_line_hint_picks_one_of_repeated_texts_and_lines_do_not_shift(self):
        # "  simp_old" is at lines 5 and 8. Edit 1 adds a line above both; edit 2 still means line 8.
        new, probs = fixer_edits.apply_edits(SRC, [
            {"line": 2, "search": "open Nat\n", "replace": "open Nat\nopen Real\n"},
            {"line": 8, "search": "  simp_old", "replace": "  rfl"},
        ])
        self.assertEqual(probs, [])
        self.assertIn("theorem t : 1 = 1 := by\n  simp_old\n", new)
        self.assertTrue(new.endswith("theorem u : 2 = 2 := by\n  rfl\n"))
        self.assertIn("open Nat\nopen Real\n", new)
        _, probs = fixer_edits.apply_edits(SRC, [{"line": 40, "search": "  simp_old", "replace": "x"}])
        self.assertIn("occurs 2 times (lines 5, 8), none at line 40", probs[0])
        _, probs = fixer_edits.apply_edits(SRC, [{"search": "  simp_old", "replace": "x"}])
        self.assertIn("(lines 5, 8; give `line` to pick one)", probs[0])
        _, probs = fixer_edits.apply_edits(SRC, [{"search": "theorem t : 1 = 1", "replace": "a"},
                                                 {"search": "t : 1 = 1 := by", "replace": "b"}])
        self.assertIn("overlap", probs[0])

    def test_line_number_prefixes_copied_from_the_prompt_are_tolerated(self):
        new, probs = fixer_edits.apply_edits(SRC, [{"search": "7| theorem u : 2 = 2 := by\n8|   simp_old",
                                                    "replace": "7| theorem u : 2 = 2 := by\n8|   rfl"}])
        self.assertEqual(probs, [])
        self.assertTrue(new.endswith("theorem u : 2 = 2 := by\n  rfl\n"))

    def test_reply_outcomes(self):
        f = fixer_edits.candidate_from_reply
        cand, kind, _ = f(SRC, _edits(("u : 2 = 2 := by\n  simp_old", "u : 2 = 2 := by\n  rfl")),
                          strip_thinking=llm_api.strip_thinking)
        self.assertEqual(kind, "edits")
        self.assertIn("rfl", cand)
        self.assertEqual(f(SRC, "", "length")[:2], (None, "truncated"))
        self.assertEqual(f(SRC, "<think>long thoughts", "length", strip_thinking=llm_api.strip_thinking)[:2],
                         (None, "truncated"))
        self.assertEqual(f(SRC, "", "stop")[:2], (None, "empty_reply"))
        self.assertEqual(f(SRC, '{"edits": []}')[:2], (None, "no_edits"))
        self.assertEqual(f(SRC, _edits(("absent", "x")))[:2], (None, "bad_edits"))
        self.assertEqual(f(SRC, "I would change simp_old.")[:2], (None, "unparseable"))
        # JSON inside a fence, after some prose.
        cand, kind, _ = f(SRC, "Here:\n```json\n" + _edits(("open Nat\n", "open Nat Real\n")) + "\n```")
        self.assertEqual(kind, "edits")
        # A whole file is accepted for a small file only.
        cand, kind, _ = f(SRC, "```lean\nimport Mathlib\n```")
        self.assertEqual((cand, kind), ("import Mathlib\n", "full_file"))
        big = SRC + "-- pad\n" * 10_000
        self.assertEqual(f(big, "```lean\nimport Mathlib\n```")[:2], (None, "unparseable"))

    def test_large_file_prompt_shows_outline_and_error_windows_only(self):
        lines = ["import Mathlib", "open Real", "namespace Foo"] + [f"-- filler {i}" for i in range(20_000)]
        lines[10_000] = "  bad_tactic"
        text = "\n".join(lines) + "\n"
        msgs = fixer_edits.build_messages("M", text, ["10001:2: unknown tactic"], "v4.33.1", "v4.34.0", 2,
                                          "edit 1: `search` occurs 0 times")
        user = msgs[1]["content"]
        self.assertLess(len(user), fixer_edits.CONTEXT_CHARS + 5_000)
        self.assertIn("import Mathlib", user)
        self.assertIn("namespace Foo", user)
        self.assertIn("10001|   bad_tactic", user)
        self.assertNotIn("filler 500\n", user)
        self.assertIn("occurs 0 times", user)            # feedback from the previous attempt
        self.assertIn('"edits"', msgs[0]["content"])
        # A small file is shown whole.
        src, whole = fixer_edits.render_source(SRC, [])
        self.assertTrue(whole)
        self.assertIn("5|   simp_old", src)


if __name__ == "__main__":
    unittest.main()
