import gzip, json, os, sys, tempfile, unittest
from unittest.mock import patch
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import apply_rules
from apply_rules import Rules, apply, code_spans, mask_noncode, scoped_opens, shift_tfae, permute_mk_out
import decl_imports
import import_closure
import lean_worker_pool
import migrate
import olean_pack
import type_successors


def code(src):
    return "".join(src[s:e] for s, e in code_spans(src))


def make_rules(d, renames, new_names=()):
    with open(os.path.join(d, "renames.jsonl"), "w") as f:
        for old, new in renames:
            f.write(json.dumps({"old": old, "new": new, "kind": "removed_alias"}) + "\n")
    with gzip.open(os.path.join(d, "names-new.txt.gz"), "wt") as f:
        f.write("\n".join(new_names))
    return Rules(d, {"removed_alias"})


class CodeSpans(unittest.TestCase):
    def test_char_literal_quote_does_not_open_string(self):
        src = "def c := '\"' ++ foo -- \"bar\"\ndef d := baz"
        self.assertEqual(code(src).split(), ["def", "c", ":=", "++", "foo", "def", "d", ":=", "baz"])

    def test_char_literal_escapes(self):
        src = r"a '\'' b '\\' c '\x41' d '\u{1F600}' e '\n' f"
        self.assertEqual(code(src).split(), list("abcdef"))

    def test_primes_in_identifiers_are_code(self):
        src = "theorem h' : x'' = y' := foo'"
        self.assertEqual(code(src), src)

    def test_raw_strings(self):
        self.assertEqual(code('a r"x\\" b'), "a  b")
        self.assertEqual(code('a r#"x"y"# b r##"p"#q"## c'), "a  b  c")
        self.assertEqual(code('for"x" y'), "for y")

    def test_nested_comments(self):
        self.assertEqual(code("a /- x /- y -/ \"z -/ b").split(), ["a", "b"])

    def test_interpolation_is_code(self):
        self.assertEqual(code('a s!"x {foo "q" + {bar}.1} y" b').split(), ["a", "foo", "+", "{bar}.1", "b"])
        self.assertEqual(code('m!"{x}" z'), "x z")

    def test_mask_keeps_offsets(self):
        src = "a -- c\n/- d -/ \"s\" b"
        m = mask_noncode(src)
        self.assertEqual(len(m), len(src))
        self.assertEqual(m.split(), ["a", "b"])


class Renames(unittest.TestCase):
    def test_short_name_left_alone_when_other_opened_namespace_has_it(self):
        with tempfile.TemporaryDirectory() as d:
            rules = make_rules(d, [("Int.foo", "Int.foo'")], ["Nat.foo", "Int.foo'"])
            out, _, _ = apply("open Nat Int\nexample := foo\n", rules)
            self.assertIn(":= foo\n", out)
            out, _, _ = apply("open Int\nexample := foo\n", rules)
            self.assertIn(":= foo'\n", out)

    def test_open_in_comment_or_open_in_scope(self):
        with tempfile.TemporaryDirectory() as d:
            rules = make_rules(d, [("Int.foo", "Int.bar")], ["Int.bar"])
            out, _, _ = apply("-- open Int\n/- open Int -/\nexample := foo\n", rules)
            self.assertIn(":= foo\n", out)
            src = "open Int in\ntheorem a : x := by\n  exact foo\n\ntheorem b := foo\n"
            out, _, _ = apply(src, rules)
            self.assertEqual(out, "open Int in\ntheorem a : x := by\n  exact bar\n\ntheorem b := foo\n")

    def test_scoped_opens(self):
        src = "open A\nnamespace B.C\nopen D in @[simp]\ntheorem t := x\nend B.C\nx"
        at = scoped_opens(src)
        self.assertEqual(at(src.index("theorem")), {"A", "B", "B.C", "D"})
        self.assertEqual(at(len(src) - 1), {"A"})

    def test_rename_skips_strings_after_char_literal(self):
        with tempfile.TemporaryDirectory() as d:
            rules = make_rules(d, [("Old.foo", "New.foo")], ["New.foo"])
            out, _, _ = apply("def c := '\"'\ndef d := Old.foo\n#eval \"Old.foo\"\n", rules)
            self.assertEqual(out, "def c := '\"'\ndef d := New.foo\n#eval \"Old.foo\"\n")


class Tfae(unittest.TestCase):
    def test_shift_is_idempotent_and_code_only(self):
        src = "-- h.out 0 2\nexample := (h.out 0 2).mp x\n#check \"h.out 0 1\"\n"
        once = shift_tfae(src, [])
        self.assertEqual(once, "-- h.out 0 2\nexample := (h.out 1 3).mp x\n#check \"h.out 0 1\"\n")
        self.assertEqual(shift_tfae(once, []), once)

    def test_mk_out_permutation_is_idempotent(self):
        src = "obtain ⟨h, k, hh, hk, rfl⟩ := mk_out_eq_mul H K g\n"
        once = permute_mk_out(src, [])
        self.assertEqual(once, "obtain ⟨h, hh, k, hk, rfl⟩ := mk_out_eq_mul H K g\n")
        self.assertEqual(permute_mk_out(once, []), once)
        cmt = "-- ⟨h, k, hh, hk, rfl⟩ := mk_out_eq_mul\n"
        self.assertEqual(permute_mk_out(cmt, []), cmt)

    def test_dot_natcast_skips_comments(self):
        src = "-- h.apply_natCast_le_one\nexact h.apply_natCast_le_one\n"
        out = apply_rules.dot_natcast(src, [])
        self.assertTrue(out.startswith("-- h.apply_natCast_le_one\n"))
        self.assertIn("(IsNonarchimedean.apply_natCast_le_one (by simp) (by simp) h)", out)
        self.assertEqual(apply_rules.dot_natcast(out, []), out)


class Imports(unittest.TestCase):
    IDX = {"foo": "Mathlib.Foo", "bar": "Mathlib.Bar"}

    def test_add_after_module_header_public_imports(self):
        src = "module\n\npublic import Mathlib.Bar\n-- import Mathlib.Foo\n\ntheorem t := foo\n"
        out, need = decl_imports.add(src, ["1:0: Unknown identifier `foo`", "Unknown identifier `bar`"], self.IDX)
        self.assertEqual(need, ["Mathlib.Foo"])
        self.assertEqual(out, "module\n\npublic import Mathlib.Bar\npublic import Mathlib.Foo\n-- import Mathlib.Foo\n\ntheorem t := foo\n")

    def test_add_plain_header_ignores_comment_imports(self):
        src = "/- import Mathlib.Foo -/\nimport Mathlib.Bar\ntheorem t := foo\n"
        out, need = decl_imports.add(src, ["Unknown identifier `foo`"], self.IDX)
        self.assertEqual(out, "/- import Mathlib.Foo -/\nimport Mathlib.Bar\nimport Mathlib.Foo\ntheorem t := foo\n")

    def test_import_closure_header_only(self):
        src = "/-! doc\nimport Fake\n-/\nimport A\ntheorem x := 1\nimport D\n"
        self.assertEqual([m.group(1) for m in import_closure.header_imports(src)], ["A"])


class Migrate(unittest.TestCase):
    def test_migrated_path_keeps_relative_path(self):
        with tempfile.TemporaryDirectory() as d:
            cwd = os.getcwd()
            try:
                os.chdir(d)
                a = migrate.migrated_path("out", "A/Basic.lean")
                b = migrate.migrated_path("out", "B/Basic.lean")
            finally:
                os.chdir(cwd)
            self.assertNotEqual(a, b)
            self.assertEqual(a, os.path.join("out", "migrated", "A", "Basic.lean"))
            self.assertTrue(migrate.migrated_path("out", "/x/y.lean").endswith(os.path.join("migrated", "x", "y.lean")))


class TypeSuccessors(unittest.TestCase):
    def write(self, d, name, rows):
        p = os.path.join(d, name)
        with open(p, "w") as f:
            f.writelines("\t".join(r) + "\n" for r in rows)
        return p

    def test_four_and_three_columns(self):
        with tempfile.TemporaryDirectory() as d:
            old = type_successors.load(self.write(d, "o", [("A.f", "t", "1", "x:x "), ("A.g", "t", "2", "x:i ")]))
            new = type_successors.load(self.write(d, "n", [("A.f'", "t", "1", "x:x "), ("A.g'", "t", "2", "y:x "),
                                                         ("A.h", "d", "2", "x:i ")]))
            rows = list(type_successors.successors(old, new))
            self.assertEqual(rows, [{"old": "A.f", "new": "A.f'", "kind": "type_match", "old_exists": False}])
            old3 = type_successors.load(self.write(d, "o3", [("A.f", "t", "1")]))
            new3 = type_successors.load(self.write(d, "n3", [("A.f'", "t", "1")]))
            self.assertEqual([r["new"] for r in type_successors.successors(old3, new3)], ["A.f'"])

    def test_only_unique_matches(self):
        old = {"A.a": ("t", "1", "s"), "A.b": ("t", "1", "s")}
        new = {"A.c": ("t", "1", "s")}
        self.assertEqual(list(type_successors.successors(old, new)), [])


class WorkerProtocol(unittest.TestCase):
    def test_match_by_id_and_skip_strays(self):
        m = lean_worker_pool._WorkerSlot._match
        self.assertIsNone(m("hello from #eval", 3, "M"))
        self.assertIsNone(m("[1, 2]", 3, "M"))
        self.assertIsNone(m('{"id": 2, "status": "ok", "module": "M"}', 3, "M"))
        self.assertEqual(m('{"id": 3, "status": "ok"}', 3, "M")["id"], 3)
        self.assertIsNotNone(m('{"status": "ok", "module": "M"}', 3, "M"))


class OleanPack(unittest.TestCase):
    def test_index_has_stat_fields_and_split_keeps_them(self):
        with tempfile.TemporaryDirectory() as d:
            lib = os.path.join(d, "lib"); os.makedirs(lib)
            for n in ("A.olean", "B.ir"):
                with open(os.path.join(lib, n), "wb") as f:
                    f.write(n.encode())
            pack = os.path.join(d, "x.pack")
            with patch.object(sys, "argv", ["olean_pack.py", pack, lib]):
                olean_pack.main()
            rows = olean_pack.read_idx(pack + ".idx")
            st = os.stat(os.path.realpath(os.path.join(lib, "A.olean")))
            self.assertEqual(rows[0][2:], (str(st.st_mtime_ns), str(st.st_dev), str(st.st_ino), os.path.realpath(os.path.join(lib, "A.olean"))))
            olean_pack.split(2, pack)
            self.assertEqual(olean_pack.read_idx(pack + ".d/1.pack.idx")[0][2:], rows[1][2:])
            with open(pack + ".d/1.pack", "rb") as f:
                self.assertEqual(f.read(4), b"B.ir")


if __name__ == "__main__":
    unittest.main()
