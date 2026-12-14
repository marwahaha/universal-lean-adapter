import os, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
from reward import headers, score
from apply_rules import Rules

RULES = Rules(os.path.join(os.path.dirname(__file__), "..", "rules", "v4.33.1-v4.34.0"),
              {"removed_alias", "new_deprecation"})
OK = {"ok": True, "errors": [], "timeout": False}
E1 = {"ok": False, "errors": [{"msg": "Unknown identifier `foo`"}], "timeout": False}
E2 = {"ok": False, "errors": [{"msg": "Unknown identifier `foo`"}, {"msg": "type mismatch"}], "timeout": False}
SRC = """import Mathlib
theorem _root_.solution (p : Prop) [Decidable p] (a b : Nat) (h : p) :
    (if p then a else b) = a := by
  exact if_pos h
"""

class T(unittest.TestCase):
    def test_clean_fix(self):
        r, _ = score(SRC, SRC.replace("if_pos h", "ite_eq_left h"), E1, OK, RULES)
        self.assertGreater(r, 0.9)

    def test_sorry_gate(self):
        r, i = score(SRC, SRC.replace("exact if_pos h", "sorry"), E1, OK, RULES)
        self.assertEqual((r, i["gate"]), (0.0, "forbidden"))

    def test_sorry_in_comment_ok(self):
        r, _ = score(SRC, SRC + "-- no sorry here\n", E1, OK, RULES)
        self.assertGreater(r, 0.9)

    def test_statement_change_gate(self):
        r, i = score(SRC, SRC.replace("= a := by", "= a ∨ True := by"), E1, OK, RULES)
        self.assertEqual((r, i["gate"]), (0.0, "statement_changed"))

    def test_statement_rename_allowed(self):
        src = SRC.replace("(h : p) :", "(h : p) (_ : if_pos = if_pos) :")
        r, _ = score(src, src.replace("if_pos", "ite_eq_left"), E1, OK, RULES)
        self.assertGreater(r, 0.9)

    def test_timeout_gate(self):
        r, _ = score(SRC, SRC, E1, {"ok": False, "errors": [], "timeout": True}, RULES)
        self.assertEqual(r, 0.0)

    def test_partial_credit_below_success(self):
        r, _ = score(SRC, SRC + "\n", E2, E1, RULES)
        self.assertTrue(0 < r < 0.5)

    def test_new_errors_penalized(self):
        r, _ = score(SRC, SRC + "\n", E1, {"ok": False, "errors": E1["errors"] + [{"msg": "x"}], "timeout": False}, RULES)
        self.assertEqual(r, 0.0)

    def assertForbidden(self, after, res=OK):
        r, i = score(SRC, after, E1, res, RULES)
        self.assertEqual((r, i.get("gate")), (0.0, "forbidden"), after)

    def test_exit_gate(self):
        self.assertForbidden(SRC.replace("import Mathlib\n", "import Mathlib\n#exit\n"))

    def test_sorry_variants_gate(self):
        for proof in ("exact sorryAx _ false", "exact (sorryAx _ false)", "exact Lean.Elab.admitGoal",
                      "exact «sorry»", "exact .admit"):
            self.assertForbidden(SRC.replace("exact if_pos h", proof))

    def test_native_decide_variants_gate(self):
        for proof in ("decide +native", "decide (config := {native := true})", "simp (config := {decide:=true})",
                      "exact ofReduceBool _ _ rfl", "exact trustCompiler"):
            self.assertForbidden(SRC.replace("exact if_pos h", proof))

    def test_import_sabotage_no_partial_credit(self):
        res = {"ok": False, "errors": [{"msg": "unknown module prefix 'Mathlib.Nonexistent'"}], "timeout": False}
        r, _ = score(SRC, "import Mathlib.Nonexistent\n" + SRC, E2, res, RULES)
        self.assertEqual(r, 0.0)

    def test_variable_injection_gate(self):
        self.assertForbidden(SRC.replace("import Mathlib\n", "import Mathlib\nvariable (hF : False)\n"))

    def test_scaffolding_gate(self):
        for pre in ("open Classical in\n", "local notation \"ℕ\" => Nat\n", "macro \"x\" : tactic => `(tactic| rfl)\n",
                    "set_option debug.skipKernelTC true in\n", "attribute [local instance] foo\n"):
            self.assertForbidden(SRC.replace("theorem", pre + "theorem"))

    def test_namespaced_duplicate_names(self):
        src = "namespace A\ntheorem foo : True := trivial\nend A\nnamespace B\ntheorem foo : 1 = 1 := rfl\nend B\n"
        self.assertEqual(headers(src), {"A.foo": ": True", "B.foo": ": 1 = 1"})
        r, i = score(src, src.replace(": True", ": 1 = 1 ∨ True"), E1, OK, RULES)
        self.assertEqual((r, i["gate"], i["theorems"]), (0.0, "statement_changed", ["A.foo"]))

    def test_header_without_assign(self):
        src = ("theorem foo : ∀ n : Nat, n = n\n  | 0 => rfl\n  | _ + 1 => rfl\n"
               "structure S where\n  x : Nat\ndef bar : Nat := 0\n")
        self.assertEqual(headers(src), {"foo": ": ∀ n : Nat, n = n", "S": "", "bar": ": Nat"})
        r, i = score(src, src.replace("def bar : Nat", "def bar : Int"), E1, OK, RULES)
        self.assertEqual((r, i["gate"], i["theorems"]), (0.0, "statement_changed", ["bar"]))

if __name__ == "__main__":
    unittest.main()
