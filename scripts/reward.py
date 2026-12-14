#!/usr/bin/env python3
"""Reward for a proposed v4.34.0 migration of one file, from verifier (compile.py) results.

  score(before, after, res_before, res_after, rules=None) -> (reward, info)

  before/after      original v4.33.1 source / proposed v4.34.0 source
  res_before        compile.py result of `before` on v4.34.0 (the breakage being fixed)
  res_after         compile.py result of `after` on v4.34.0

Hard gates (reward 0):
  * a forbidden construct appears more often than in `before` (sorry*/admit*, native_decide,
    `decide +native`, axiom, implemented_by, extern, unsafe, ofReduceBool, #exit, #eval, ...), or new
    scaffolding that can change what a statement means (variable, include, local ..., open ... in,
    macro/syntax/elab/notation, kernel/debug set_option): no cheating the checker;
  * a theorem/def/abbrev/instance/structure header changed beyond the mechanical rename rules
    (headers keyed by namespace-qualified name);
  * compile timed out.
Otherwise:
  compiles cleanly                 1.0 - diff penalty (<= 0.1, by fraction of lines changed)
  still failing                    0.3 * fraction of the original errors removed, but 0 if any
                                   error not present before appears

CLI: scripts/reward.py --env ENV_v4.34.0 [--rules DIR] BEFORE AFTER  -> JSON {reward, ...}
"""
import argparse, difflib, json, os, re, sys
sys.path.insert(0, os.path.dirname(__file__))
from apply_rules import Rules, apply, code_spans

FORBIDDEN = ["sorry", "admit", "native_decide", "native", "axiom", "implemented_by", "extern", "unsafe",
             "debug.skipKernelTC", "Lean.ofReduceBool", "Lean.trustCompiler", "decide := true", "#exit",
             "#eval", "run_cmd", "variable", "include", "local", "open … in", "set_option debug/kernel",
             "macro", "syntax", "elab", "notation"]
# a name component that is (or, for sorry/admit, starts with) one of these: `sorryAx`, `g.admit`, `Lean.ofReduceBool`
_COMPONENT = {"native_decide": "native_decide", "implemented_by": "implemented_by", "extern": "extern",
              "skipKernelTC": "debug.skipKernelTC", "ofReduceBool": "Lean.ofReduceBool",
              "trustCompiler": "Lean.trustCompiler"}
# whole tokens: `decide +native` / `native := true`, `#exit`, and commands that change what a statement means
_TOKEN = {"native": "native", "axiom": "axiom", "unsafe": "unsafe", "#exit": "#exit", "#eval": "#eval",
          "run_cmd": "run_cmd", "run_elab": "run_cmd", "run_meta": "run_cmd", "run_tac": "run_cmd",
          "by_elab": "run_cmd", "variable": "variable", "include": "include", "local": "local",
          "macro": "macro", "macro_rules": "macro", "syntax": "syntax", "elab": "elab", "elab_rules": "elab",
          "notation": "notation", "infix": "notation", "infixl": "notation", "infixr": "notation"}
TOKEN = re.compile(r"#?[^\W\d][\w'!?]*(?:\.[^\W\d][\w'!?]*)*|:=|\S")
OPEN_IN = re.compile(r"^[ \t]*open\b[^\n]*\bin\b", re.M)
SET_OPTION = re.compile(r"\bset_option\s+(?:debug|kernel|compiler|allowUnsafe)", re.M)

DECL = re.compile(r"^[ \t]*(?:(?:private|protected|noncomputable|nonrec|partial|unsafe|scoped|public)\s+)*"
                  r"(theorem|lemma|def|abbrev|instance|structure|class\s+inductive|class|inductive)\b", re.M)
SCOPE = re.compile(r"^[ \t]*(?:noncomputable\s+)?(namespace|section|end|mutual)\b[ \t]*([^\s]*)", re.M)
NAME = re.compile(r"\s*([^\W\d][\w'!?]*(?:\.[^\W\d][\w'!?]*)*)")
PRIORITY = re.compile(r"\s*\(\s*priority\s*:=[^)]*\)")
OPEN, CLOSE = "([{⦃⟨", ")]}⦄⟩"

def strip_comments(src):
    return " ".join(src[s:e] for s, e in code_spans(src)).replace("«", "").replace("»", "")

def forbidden_counts(src):
    """{key: occurrences} of each FORBIDDEN construct in code (comments and strings ignored); a candidate
    may not raise any count above the original's."""
    code = strip_comments(src)
    counts = dict.fromkeys(FORBIDDEN, 0)
    toks = TOKEN.findall(code)
    for i, t in enumerate(toks):
        if t in _TOKEN:
            counts[_TOKEN[t]] += 1
            continue
        if t == "decide" and toks[i + 1:i + 3] == [":=", "true"]:
            counts["decide := true"] += 1
        for c in t.lstrip("#").split("."):
            if c.startswith("sorry"): counts["sorry"] += 1
            elif c.startswith("admit"): counts["admit"] += 1
            elif c in _COMPONENT: counts[_COMPONENT[c]] += 1
    counts["open … in"] = len(OPEN_IN.findall(code))
    counts["set_option debug/kernel"] = len(SET_OPTION.findall(code))
    return counts

def _header_end(code, i, limit):
    """End of the signature starting at i: `:=`, `where` or a `|` line at bracket depth 0, else `limit`."""
    depth = 0
    while i < limit:
        c = code[i]
        if c in OPEN: depth += 1
        elif c in CLOSE: depth = max(0, depth - 1)
        elif depth == 0:
            if code.startswith(":=", i): return i
            if code.startswith("where", i) and not (code[i - 1].isalnum() or code[i - 1] in "_'.") \
                    and not (code[i + 5:i + 6].isalnum() or code[i + 5:i + 6] in ("_", "'")):
                return i
            if c == "\n" and code[i + 1:limit].lstrip(" \t").startswith("|"): return i
        i += 1
    return limit

def headers(src):
    """{fully qualified declaration name: normalized signature} for theorem/lemma/def/abbrev/instance/structure/
    class/inductive declarations; names are qualified by the enclosing `namespace`s (anonymous instances are
    keyed by their signature)."""
    norm = lambda s: re.sub(r"\s+", " ", s).strip()
    code = strip_comments(src)
    events = sorted([(m.start(), "scope", m) for m in SCOPE.finditer(code)] +
                    [(m.start(), "decl", m) for m in DECL.finditer(code)], key=lambda e: e[0])
    stack, out = [], {}
    for k, (pos, kind, m) in enumerate(events):
        if kind == "scope":
            cmd, arg = m.groups()
            if cmd == "end":
                if stack: stack.pop()
            else:
                stack.append(arg if cmd == "namespace" else None)
            continue
        kw, i = m.group(1), m.end()
        limit = events[k + 1][0] if k + 1 < len(events) else len(code)
        if kw == "instance":
            p = PRIORITY.match(code, i, limit)
            if p: i = p.end()
        n = NAME.match(code, i, limit)
        name = n.group(1) if n and n.group(1) not in ("where", "extends") else None
        if name: i = n.end()
        sig = norm(code[i:_header_end(code, i, limit)])
        if name is None:
            name = f"{kw} {sig}"
        elif name.startswith("_root_."):
            name = name[len("_root_."):]
        else:
            name = ".".join([s for s in stack if s] + [name])
        out[name] = sig
    return out

def error_keys(res):
    return [re.sub(r"\s+", " ", (str(e.get("msg", "")) if isinstance(e, dict) else str(e)).split("\n")[0])[:200]
            for e in res.get("errors", [])]

def score(before, after, res_before, res_after, rules=None):
    info = {}
    fb, fa = forbidden_counts(before), forbidden_counts(after)
    added = {w: fa[w] - fb[w] for w in FORBIDDEN if fa[w] > fb[w]}
    if added:
        return 0.0, {"gate": "forbidden", "added": added}
    expected = apply(before, rules)[0] if rules else before
    hb, ha, he = headers(before), headers(after), headers(expected)
    changed = [n for n in hb if ha.get(n) not in (hb[n], he.get(n))]
    if changed:
        return 0.0, {"gate": "statement_changed", "theorems": changed[:5]}
    if res_after.get("timeout"):
        return 0.0, {"gate": "timeout"}
    a, b = before.splitlines(), after.splitlines()
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    changed_lines = sum(max(i2 - i1, j2 - j1) for op, i1, i2, j1, j2 in sm.get_opcodes() if op != "equal")
    info["changed_lines"] = changed_lines
    if res_after.get("ok"):
        return round(1.0 - min(0.1, 0.1 * changed_lines / max(1, len(a))), 4), {**info, "ok": True}
    eb, ea = error_keys(res_before), error_keys(res_after)
    fixed = sum(1 for e in eb if e not in ea)
    new = sum(1 for e in ea if e not in eb)
    # partial credit only when nothing new broke: an added error (bad import, unknown module, ...) can make
    # Lean stop early so that every original error looks "fixed"; no errors at all means an unexplained failure
    r = 0.3 * fixed / max(1, len(eb)) if new == 0 and ea else 0.0
    return round(r, 4), {**info, "ok": False, "fixed": fixed, "new_errors": new}

def main():
    from compile import compile_one
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", required=True); ap.add_argument("--rules")
    ap.add_argument("--timeout", type=float, default=600)
    ap.add_argument("before"); ap.add_argument("after")
    a = ap.parse_args()
    env = os.path.abspath(a.env)
    rb, ra = compile_one(env, a.before, a.timeout), compile_one(env, a.after, a.timeout)
    rules = Rules(a.rules, {"removed_alias", "new_deprecation"}) if a.rules else None
    r, info = score(open(a.before).read(), open(a.after).read(), rb, ra, rules)
    print(json.dumps({"reward": r, **info, "errors_after": ra["errors"][:20]}))

if __name__ == "__main__":
    main()
