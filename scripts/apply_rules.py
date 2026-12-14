#!/usr/bin/env python3
"""Apply mechanical migration rules (constant renames, module renames) to Lean source.

  scripts/apply_rules.py --rules rules/v4.33.1-v4.34.0 [--kinds removed_alias,new_deprecation,type_match] FILE...
      rewrites files in place (or --out-dir DIR) and prints one JSON line of edits per file.

Identifiers are rewritten only outside comments and string literals. A source identifier
`a.b.c` matches a rename `X.Y.c -> X.Y.d` when its trailing components equal the old
name's trailing components. If only the last component changes, just that component is
replaced (works for `open` namespaces; dot notation `h.foo` is left alone, its receiver type is unknown); otherwise the identifier must be
the full old name and is replaced by the full new name. Suffix matches that map to
different replacements are reported as ambiguous and left alone.
"""
import argparse, gzip, json, os, re, sys
from collections import defaultdict

ID_START = r"[^\W\d]|[«]"
ID_CHAR = r"[\w'!?₀-₉ₐ-ₜᵢ-ᵪ]"
IDENT = re.compile(rf"(?:(?:{ID_START}){ID_CHAR}*|«[^»]*»)(?:\.(?:(?:{ID_START}){ID_CHAR}*|«[^»]*»))*")
OPEN = re.compile(r"^\s*(?:(?:private|public|protected|noncomputable)\s+)*(open|namespace)\s+(?:scoped\s+)?([^\n]*)", re.M)
IMPORT = re.compile(r"^(\s*(?:public\s+)?(?:meta\s+)?import\s+(?:all\s+)?)(\S+)", re.M)

_CHAR = re.compile(r"'(?:\\(?:x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|u\{[0-9a-fA-F]+\}|.)|[^\\'\n])'")
_RAW = re.compile(r'r(#*)"')
_ISTR = re.compile(r'[sfm]!"')
_IDC = re.compile(ID_CHAR)

def code_spans(src):
    """Yield (start, end) of regions that are code (not comments/strings).

    Handles nested `/- -/`, `--`, string escapes, char literals (`'"'`, `'\\''`, `'\\x41'`; a `'`
    right after an identifier character is part of the identifier, e.g. `h'`), raw strings
    `r"…"` / `r#"…"#`, and interpolated strings `s!"…{e}…"` (also `f!`, `m!`), whose `{e}` parts
    are yielded as code."""
    spans = []
    _scan_code(src, 0, spans, False)
    for s, e in spans:
        yield s, max(s, e)

def _scan_code(src, i, spans, nested):
    """Append code spans from i on; inside an interpolation (nested) stop after the closing `}`."""
    n, start, depth = len(src), i, 0
    while i < n:
        c = src[i]
        if src.startswith("--", i):
            spans.append((start, i)); j = src.find("\n", i); i = n if j < 0 else j; start = i
        elif src.startswith("/-", i):
            spans.append((start, i)); d, i = 1, i + 2
            while i < n and d:
                if src.startswith("/-", i): d += 1; i += 2
                elif src.startswith("-/", i): d -= 1; i += 2
                else: i += 1
            start = i
        elif c == '"':
            spans.append((start, i)); i = _scan_str(src, i + 1, spans, False); start = i
        elif c in "'rsfm" and not (i and _IDC.match(src[i - 1])) and \
                (m := (_CHAR if c == "'" else _RAW if c == "r" else _ISTR).match(src, i)):
            spans.append((start, i))
            if c == "'":
                i = m.end()
            elif c == "r":
                close = '"' + m.group(1); j = src.find(close, m.end()); i = n if j < 0 else j + len(close)
            else:
                i = _scan_str(src, m.end(), spans, True)
            start = i
        elif nested and c == "{":
            depth += 1; i += 1
        elif nested and c == "}":
            if not depth:
                spans.append((start, i)); return i + 1
            depth -= 1; i += 1
        else:
            i += 1
    spans.append((start, n))
    return n

def _scan_str(src, i, spans, interp):
    """End offset (after the closing quote) of a string body starting at i."""
    n = len(src)
    while i < n and src[i] != '"':
        if src[i] == "\\": i += 2
        elif interp and src[i] == "{": i = _scan_code(src, i + 1, spans, True)
        else: i += 1
    return min(i + 1, n)

def mask_noncode(src):
    """src with comments and string literals blanked to spaces (newlines kept): offsets are unchanged."""
    out, last = [], 0
    for s, e in code_spans(src):
        out.append(re.sub(r"[^\n]", " ", src[last:s])); out.append(src[s:e]); last = max(last, e)
    out.append(re.sub(r"[^\n]", " ", src[last:]))
    return "".join(out)

def in_code(src):
    """pos -> whether pos lies in code (not in a comment or string literal)."""
    import bisect
    spans = [(s, e) for s, e in code_spans(src) if s < e]
    starts = [s for s, _ in spans]
    def f(pos):
        k = bisect.bisect_right(starts, pos) - 1
        return k >= 0 and pos < spans[k][1]
    return f

def write_atomic(path, text):
    """Write text to path via a temporary file in the same directory and os.replace: readers (and a
    resumed run after a crash) see either the old or the new contents, never a truncated file."""
    import tempfile
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=d, prefix="." + os.path.basename(path) + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", newline="") as f:
            f.write(text)
        try: os.chmod(tmp, os.stat(path).st_mode & 0o7777)
        except OSError: os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try: os.remove(tmp)
        except OSError: pass
        raise


def rule_versions(rules_dir):
    """(source, target) versions of a rule set: versions.json {"from","to"} or the directory name <from>-<to>."""
    p = os.path.join(rules_dir, "versions.json")
    if os.path.exists(p):
        v = json.load(open(p)); return v["from"], v["to"]
    return tuple(os.path.basename(os.path.normpath(rules_dir)).split("-", 1))

class Rules:
    def __init__(self, d, kinds):
        self.by_last = defaultdict(list)
        for r in map(json.loads, open(os.path.join(d, "renames.jsonl"))):
            if r["kind"] in kinds:
                self.by_last[r["old"].split(".")[-1]].append((r["old"].split("."), r["new"].split("."), r["kind"]))
        p = os.path.join(d, "names-new.txt.gz")
        self.new_names = set(gzip.open(p, "rt").read().split()) if os.path.exists(p) else set()
        self.args = {}
        self.tfae_shift = os.path.exists(os.path.join(d, "tfae_out_1based"))
        for f in ("binder_changes.jsonl", "arg_rules.jsonl"):
            q = os.path.join(d, f)
            if os.path.exists(q):
                for r in map(json.loads, open(q)):
                    self.args[r["old"]] = r
        self.modules = {}
        p = os.path.join(d, "modules.jsonl")
        if os.path.exists(p):
            self.modules = {r["old"]: r["new"] for r in map(json.loads, open(p))}

    def rewrite_ident(self, tok, opened=frozenset()):
        """Return (replacement, None), or (None, candidates) if ambiguous, or (None, None)."""
        parts = tok.split(".")
        cands = set()
        for old, new, kind in self.by_last.get(parts[-1], ()):
            k = 0
            while k < min(len(parts), len(old)) and parts[-1 - k] == old[-1 - k]:
                k += 1
            if k == len(parts) == len(old):          # full name written out
                cands.add(".".join(new)); continue
            if tok in self.new_names:                # names something else that still exists
                continue
            same_ns = old[:-1] == new[:-1]
            if k == len(parts):                      # suffix of old: needs `open`/`namespace`
                ns = ".".join(old[:-k])
                # like apply_args: the short name may mean a constant of another opened namespace
                if ns in opened and not any(f"{o}.{tok}" in self.new_names for o in opened if o != ns):
                    cands.add(".".join(parts[:-1] + [new[-1]]) if same_ns else ".".join(new))
        if len(cands) == 1:
            return cands.pop(), None
        return None, (sorted(cands) if cands else None)

def opened_namespaces(src):
    """Namespaces made available by `open X Y` / `open X in` / `namespace A.B` anywhere in the file."""
    out = set()
    for kw, rest in OPEN.findall(src):
        rest = re.split(r"\s(?:in|hiding|renaming)\b|\(|--", " " + rest)[0]
        for ns in rest.split():
            out.add(ns)
            if kw == "namespace":
                ps = ns.split(".")
                out.update(".".join(ps[:i]) for i in range(1, len(ps)))
    return out

CLOSE = re.compile(r"\s*(?:$|[)\]},:|]|:=|=>|←|→|\b(?:at|with|then|else|by|fun|do|in)\b)")

PROJ = re.compile(r"(?:\.(?:\d+|[^\W\d][\w']*))*")

def parse_arg(src, i, head=None):
    """End offset of one simple application argument starting at/after i (identifier, number, or a
    bracketed group without `:=`), or None."""
    m = re.compile(r"[ \t]+").match(src, i)
    j = m.end() if m else i
    if j == i and (c := re.compile(r"[ \t]*\n([ \t]+)(?=[(\[])").match(src, i)):
        h = i if head is None else head
        ls = src.rfind("\n", 0, h) + 1
        if len(c.group(1)) > len(src[ls:h]) - len(src[ls:h].lstrip(" \t")): j = c.end()
    if j == i or CLOSE.match(src, j): return None
    if src[j] in "([":
        depth, k = 0, j
        while k < len(src):
            c = src[k]
            if c in "([{": depth += 1
            elif c in ")]}":
                depth -= 1
                if depth == 0: break
            k += 1
        if depth or re.match(r"[(\[]\s*[\w'.]+\s*:=", src[j:k]): return None
        return j, PROJ.match(src, k + 1).end()
    m = IDENT.match(src, j) or re.compile(r"\d+").match(src, j)
    if not m: return None
    e = m.end()
    while e < len(src) and src[e] in "[⟦":
        close, depth, k = {"[": "]", "⟦": "⟧"}[src[e]], 0, e
        while k < len(src):
            depth += src[k] == src[e]
            depth -= src[k] == close
            if depth == 0: break
            k += 1
        if depth: return None
        e = k + 1
    return j, PROJ.match(src, e).end()

HEAD_KW = {"show", "exact", "refine", "apply", "from", "by", "then", "else", "have", "let", "return", "calc", "use", "exists", "at"}

def arg_rule(src, m, r):
    """(start, end, replacement) for the application of r's constant at match m, or None."""
    if r["kind"] == "explicit_to_named":
        ch = dict(r.get("changes") or [[r["index"], r["binder"]]])
        spans, i = [], m.end()
        while len(spans) <= max(ch):
            a = parse_arg(src, i)
            if not a: break
            spans.append(a); i = a[1]
        if not any(k in ch for k in range(len(spans))): return None
        out = "".join("" if k in ch and src[a:b].strip() == "_" else
                      src[(spans[k - 1][1] if k else m.end()):a] + (f"({ch[k]} := {src[a:b]})" if k in ch else src[a:b])
                      for k, (a, b) in enumerate(spans))
        return m.end(), i, out
    if r["kind"] == "permute":
        named, j = set(), m.end()
        while (t := re.compile(r"\s*\(\s*([\w']+)\s*:=").match(src, j)):
            named.add(t.group(1))
            d, k = 0, src.index("(", j)
            for k in range(k, len(src)):
                d += src[k] == "("; d -= src[k] == ")"
                if d == 0: break
            j = k + 1
        spans, i = [], j
        while len(spans) < max(k for k in r["order"] if isinstance(k, int)) + 1:
            a = parse_arg(src, i, m.start())
            if not a: return None
            b = a[1]
            while (t := re.compile(r"\.[\w']+").match(src, b)): b = t.end()
            spans.append(src[a[0]:b]); i = b
        fill = [v for b, v in (r.get("fill") or {}).items() if b not in named]
        return j, i, " " + " ".join(fill + [spans[k] if isinstance(k, int) else k for k in r["order"]])
    args, i = [], m.end()
    while len(args) < 2:
        a = parse_arg(src, i)
        if not a: break
        args.append(src[a[0]:a[1]]); i = a[1]
    if r["kind"] == "prepend_args":
        j = m.end()
        while (t := re.compile(r"[ \t]*\(\s*[\w']+\s*:=").match(src, j)):
            d, k = 0, src.index("(", j)
            for k in range(k, len(src)):
                d += src[k] == "("; d -= src[k] == ")"
                if d == 0: break
            j = k + 1
        if (a := parse_arg(src, j)) and r.get("skip_if") and re.search(r["skip_if"], src[a[0]:a[1]]):
            return None
        if not a and not (re.search(r"\bapply\s+$", src[:m.start()]) and re.match(r"[ \t]*(\n|$)", src[j:])):
            return None
        return j, j, " " + r["text"]
    if r["kind"] == "drop_arg":
        drop = set(r.get("indices") or [r["index"]])
        spans, i = [], m.end()
        npos = 0
        while npos <= max(drop):
            if (t := re.compile(r"[ \t]*(?:\n[ \t]+)?(\()\s*[\w']+\s*:=").match(src, i)):
                d, k = 0, t.start(1)
                for k in range(k, len(src)):
                    d += src[k] == "("; d -= src[k] == ")"
                    if d == 0: break
                spans.append((t.start(1), k + 1, None)); i = k + 1
                continue
            a = parse_arg(src, i, m.start())
            if not a: return None
            b = a[1]
            while (t := re.compile(r"\.[\w']+").match(src, b)): b = t.end()
            spans.append((a[0], b, npos)); i = b
            npos += 1
        out = "".join(src[(spans[k - 1][1] if k else m.end()):a] + ("" if p in drop else src[a:b])
                      for k, (a, b, p) in enumerate(spans))
        return m.end(), i, out
    if r["kind"] == "app1":
        if not args:
            ls = src.rfind("\n", 0, m.start()) + 1
            ind = len(src[ls:]) - len(src[ls:].lstrip(" "))
            end = src.find("\n", m.end())
            while end >= 0 and src[m.end():end].strip() == "":
                nxt = src.find("\n", end + 1)
                line = src[end + 1:nxt if nxt >= 0 else len(src)]
                if not line.strip() or len(line) - len(line.lstrip(" ")) <= ind: break
                return m.start(), nxt if nxt >= 0 else len(src), r["new"]
            return m.start(), m.end(), r["new"]
        a = parse_arg(src, m.end())
        b = a[1]
        while (t := re.compile(r"\.[\w']+").match(src, b)):
            b = t.end()
        return m.start(), b, r["new"]
    if r["kind"] == "swap2":
        if len(args) == 2: return m.start(), i, f'{r["new"]} {args[1]} {args[0]}'
        if len(args) == 1:
            lam = f'fun p => {r["new"]} p {args[0]}'
            wrapped = m.start() > 0 and src[m.start() - 1] == "(" and src[i:].lstrip(" \t")[:1] == ")"
            ls = src.rfind("\n", 0, m.start()) + 1
            ind = len(src[ls:]) - len(src[ls:].lstrip(" "))
            nl = src.find("\n", i)
            if not wrapped and nl >= 0 and src[i:nl].strip() == "":
                nxt = src[nl + 1:]
                k = nl + 1 + len(nxt) - len(nxt.lstrip(" "))
                if k - nl - 1 > ind and src[k:k + 1] == "(":
                    d = 0
                    for e in range(k, len(src)):
                        d += (src[e] == "(") - (src[e] == ")")
                        if d == 0:
                            return m.start(), e + 1, f'{r["new"]} {src[k:e + 1]} {args[0]}'
            pt = re.search(r"(?:[\w'.]+|[)\]}])$", src[:m.start() - 1].rstrip(" \t"))
            if wrapped and (not pt or pt.group(0) in HEAD_KW):
                k = src.index(")", i) + 1
                while k < len(src) and src[k] in " \t\n":
                    k += 1
                if k < len(src) and src[k] == "(" and "\n\n" not in src[i:k]:
                    d = 0
                    for e in range(k, len(src)):
                        d += (src[e] == "(") - (src[e] == ")")
                        if d == 0:
                            return m.start() - 1, e + 1, f'{r["new"]} {src[k:e + 1]} {args[0]}'
            return m.start(), i, lam if wrapped else f"({lam})"
    return None

_OUT_ARG = r"(\d+\b|\(\s*\d+\s*-\s*1\s*\))"
OUT_IDX = re.compile(r"(\.out[ \t]+)" + _OUT_ARG + r"([ \t]+)" + _OUT_ARG)

def _out_shift(a):
    return a.strip("()").split("-")[0].strip() if a.startswith("(") else str(int(a) + 1)

# The version-shifting passes below (shift_tfae, permute_mk_out) are not idempotent by nature:
# `h.out 0 2` -> `h.out 1 3` -> `h.out 2 4`, and swapping two pattern fields twice undoes the swap.
# apply_rules.py edits files in place, so running it twice must not shift twice. Rather than add a
# marker to the source, each pass only fires when the text itself shows the source-version form:
#   shift_tfae      - only if some `.out` index in code is `0` or `(n - 1)` (impossible/unidiomatic
#                     once indices are 1-based); a migrated file never contains either, so a
#                     second run is a no-op. (A 0-based file whose indices are all >= 1 is left
#                     for the compiler/model loop instead of being guessed at.)
#   permute_mk_out  - skipped when the field names already read as the target order
#                     (`⟨h, hh, k, hk, _⟩`: proof `h<x>` right after its element `x`); fully
#                     unconventional names (`⟨a, b, c, d, _⟩`) cannot be told apart and are swapped.
# All the 4.34 passes only touch code, never comments or string literals.

def shift_tfae(src, edits):
    """List.TFAE.out became 1-based in 4.34: `h.out 0 2` -> `h.out 1 3`."""
    ms = [m for s, e in code_spans(src) for m in OUT_IDX.finditer(src, s, e)]
    if not any(a == "0" or a.startswith("(") for m in ms for a in (m.group(2), m.group(4))):
        return src
    out, last = [], 0
    for m in ms:
        out.append(src[last:m.start()])
        out.append(f"{m.group(1)}{_out_shift(m.group(2))}{m.group(3)}{_out_shift(m.group(4))}")
        last = m.end()
        edits.append({"kind": "tfae_out_1based", "offset": m.start()})
    out.append(src[last:])
    return "".join(out)

_F = r"\s*[\w'.]+\s*"
MKOUT = re.compile(r"(⟨" + _F + r",)(" + _F + r"),(" + _F + r")(," + _F + r",\s*[^⟨⟩,]+?⟩\s*:=\s*(?:\(\s*)?(?:DoubleCoset\.)?mk_out_eq_mul\b)")
MKOUT_RC = re.compile(r"(rcases\s+(?:\(\s*)?(?:DoubleCoset\.)?mk_out_eq_mul\b[^\n]*?\bwith\s*⟨" + _F + r",)(" + _F + r"),(" + _F + r")(," + _F + r",\s*[^⟨⟩,]+?⟩)")

def permute_mk_out(src, edits):
    """4.34 `DoubleCoset.mk_out_eq_mul` is `∃ h ∈ H, ∃ k ∈ K, _`: `⟨h, k, hh, hk, e⟩` -> `⟨h, hh, k, hk, e⟩`."""
    def sw(m):
        a, b = m.group(2), m.group(3)
        if not code(m.start()):
            return m.group(0)
        first = re.search(r"([\w'.]+)\s*,$", m.group(1)).group(1)
        fourth = re.match(r",\s*([\w'.]+)", m.group(4)).group(1)
        new_form = a.strip() == "h" + first or fourth == "h" + b.strip()   # ⟨h, hh, k, hk, _⟩
        old_form = b.strip() == "h" + first or fourth == "h" + a.strip()   # ⟨h, k, hh, hk, _⟩
        if new_form and not old_form:
            return m.group(0)
        edits.append({"kind": "mk_out_eq_mul_pattern", "offset": m.start()})
        return m.group(1) + a[:len(a) - len(a.lstrip())] + b.strip() + a[len(a.rstrip()):] + "," + \
            b[:len(b) - len(b.lstrip())] + a.strip() + b[len(b.rstrip()):] + m.group(4)
    for pat in (MKOUT, MKOUT_RC):
        code = in_code(src)
        src = pat.sub(sw, src)
    return src

OPEN_IN = re.compile(r"\sin\b")
ATTR_LINE = re.compile(r"\s*@\[")

def scoped_opens(src):
    """pos -> namespaces open at pos, tracking `section`/`namespace` ... `end` scopes.

    Comments and strings are ignored. `open X in` applies only to the command that follows it: up
    to the next line starting in column 0 after that command's first line (attribute lines and
    further `open … in` lines in between belong to the same command)."""
    import bisect
    stack, pts, off, temp = [set()], [], 0, []   # temp: [namespaces, started] per `open … in`
    for line in mask_noncode(src).split("\n"):
        t = line.strip()
        if t:
            m = re.match(r"(?:(?:public|private|noncomputable)\s+)*(section|namespace|end|open)\b\s*(.*)", t)
            open_in = bool(m and m.group(1) == "open" and OPEN_IN.search(" " + m.group(2)))
            if line[0] not in " \t":
                temp = [x for x in temp if not x[1]]
            if not open_in and not ATTR_LINE.match(line):
                for x in temp: x[1] = True
            if m:
                kw, rest = m.groups()
                if kw in ("section", "namespace"):
                    fr = set()
                    if kw == "namespace" and rest:
                        ps = rest.split()[0].split(".")
                        fr.update(".".join(ps[:i]) for i in range(1, len(ps) + 1))
                    stack.append(fr)
                elif kw == "end":
                    if len(stack) > 1: stack.pop()
                else:
                    rest = re.sub(r"^scoped\s+", "", rest)
                    names = set(re.split(r"\s(?:in|hiding|renaming)\b|\(|--", " " + rest)[0].split())
                    if open_in:
                        after = OPEN_IN.split(" " + rest, 1)[1].strip()   # same-line command?
                        temp.append([names, bool(after) and not ATTR_LINE.match(after)])
                    else:
                        stack[-1].update(names)
            cur = frozenset().union(*stack, *(x[0] for x in temp))
            if not pts or pts[-1][1] != cur:
                pts.append((off, cur))
        off += len(line) + 1
    offs = [o for o, _ in pts]
    return lambda pos: pts[bisect.bisect_right(offs, pos) - 1][1] if offs and offs[0] <= pos else frozenset()

def apply_args(src, rules, opened, edits, kinds=None):
    if not rules.args: return src
    out, last = [], 0
    at = scoped_opens(src)
    for s, e in code_spans(src):
        for m in IDENT.finditer(src, s, e):
            if m.start() < last: continue
            tok = m.group(0); r = rules.args.get(tok)
            if r is None and r is not False:
                opened = at(m.start())
                for full, rr in rules.args.items():   # short name under `open`/`namespace`, unambiguous
                    ns = next((o for o in opened if full == f"{o}.{tok}"), None)
                    if ns and rr["kind"] in ("explicit_to_named", "swap2", "app1", "drop_arg", "prepend_args", "permute") and \
                       not any(f"{o}.{tok}" in rules.new_names for o in opened if o != ns):
                        r = rr
            if not r or (kinds and r["kind"] not in kinds): continue
            if m.start() > 0 and src[m.start() - 1] in ".@": continue
            fix = arg_rule(src, m, r)
            if not fix: continue
            a, b, rep = fix
            out.append(src[last:a]); out.append(rep); last = b
            edits.append({"kind": r["kind"], "old": tok, "offset": m.start()})
    out.append(src[last:])
    return "".join(out)

TACTIC_WORDS = set("""induction cases rcases obtain simp simp_all dsimp exact apply intro intros refine rw rwa erw
constructor use calc show have let ext congr omega ring linarith nlinarith norm_num aesop decide trivial rfl tauto
positivity gcongr field_simp push_neg contrapose by_contra by_cases exfalso left right split subst unfold change
specialize generalize revert clear exists symm trans funext interval_cases fin_cases polyrith abel group
measurability continuity fun_prop filter_upwards convert ring_nf norm_cast push_cast exact_mod_cast lift choose
set suffices refine_lift induction' cases' rintro injection contradiction assumption simpa infer_instance
nofun nomatch match fun first repeat iterate any_goals all_goals try focus done sorry admit""".split())

PROOF_SUFFIX = {"mp", "mpr", "1", "2", "symm", "le", "ge", "trans", "elim", "resolve_left", "resolve_right", "not", "ne", "ne'", "lt", "left", "right", "imp", "out", "trans_le", "trans_lt", "antisymm", "subset", "eq", "def"}
CZ_LIST = re.compile(r"\b(?:rw|rwa|erw|rewrite|simp only|nth_rw \d+(?: \d+)*)\s*\[")
CZ_NAME = re.compile(r"(?<![\w.'])MvPolynomial\.coeff_zero(?![\w'.])")

def coeff_zero_pointwise(src, edits):
    """4.34 `MvPolynomial.coeff_zero : coeff 0 = 0` is a Finsupp equality (4.33: `coeff m 0 = 0`):
    `coeff_zero m` -> `DFunLike.congr_fun coeff_zero m`; in rw/simp-only lists add `Finsupp.zero_apply` after it."""
    out, last, code = [], 0, in_code(src)
    for m in CZ_NAME.finditer(src):
        i, j = m.start(), m.end()
        if not code(i) or re.search(r"DFunLike\.congr_fun\s*\(?$", src[max(0, i - 21):i]):
            continue
        head = src[max(0, i - 300):i]
        k = head.rfind("[")
        in_list = k >= 0 and "]" not in head[k:] and CZ_LIST.search(head[:k + 1][-40:]) is not None
        nm = re.match(r"(?:[ \t]*\(\s*[\w']+\s*:=[^()]*\))+", src[j:])
        jn = j + (nm.end() if nm else 0)
        a = re.match(r"[ \t]+(?=[^\s,\]\)←:=|])", src[jn:])
        if a and not re.match(r"(?:at|with|using|in|then|else|by|<;>)\b", src[jn + a.end():]):
            fn = "MvPolynomial.coeff_zero" + (" " + src[j:jn].strip() if nm else "")
            out.append(src[last:i]); out.append("DFunLike.congr_fun " + (f"({fn})" if nm else fn)); last = jn
            edits.append({"kind": "coeff_zero_pointwise", "offset": i})
        elif in_list and re.match(r"\s*[,\]]", src[j:]) and not re.search(r"←\s*$", head) and "Finsupp.zero_apply" not in head[k:] + src[j:src.find("]", j)]:
            out.append(src[last:j]); out.append(", Finsupp.zero_apply"); last = j
            edits.append({"kind": "coeff_zero_pointwise", "offset": i})
    out.append(src[last:])
    return "".join(out)


DDX_RING = re.compile(r"d⁄dX[ \t]+(?!\(\s*R\s*:=)([^\W\d][\w'₀-₉]*_\[[^\]]*\]|[^\W\d][\w'₀-₉]*(?:\.[\w']+)*|\([^()]*\))")

def ddx_ring_named(src, edits):
    """4.34 `PowerSeries.derivative` (notation `d⁄dX`) takes the ring implicitly: `d⁄dX R` -> `(PowerSeries.derivative (R := R))`."""
    code = in_code(src)
    def sub(m):
        if not code(m.start()):
            return m.group(0)
        edits.append({"kind": "ddx_ring_named", "offset": m.start()})
        return f"(PowerSeries.derivative (R := {m.group(1)}))"
    return DDX_RING.sub(sub, src)


DOT_NATCAST = re.compile(r"(?<![\w.'])([A-Za-z_][\w']*)\.apply_natCast_le_one\b")


def dot_natcast(src, edits):
    """4.34 IsNonarchimedean.apply_natCast_le_one takes (f 0 ≤ f 1) (f 1 = 1) before the hypothesis."""
    code = in_code(src)
    def sub(m):
        if m.group(1) == "IsNonarchimedean" or not code(m.start()):
            return m.group(0)
        edits.append({"kind": "dot_natcast", "offset": m.start()})
        return f"(IsNonarchimedean.apply_natCast_le_one (by simp) (by simp) {m.group(1)})"
    return DOT_NATCAST.sub(sub, src)


PMAP = re.compile(r"\bProbabilityMeasure\.map\b|(?<=[\w'\)»])\.map\b")
NAMED_F = re.compile(r"\s*\(\s*f\s*:=")


def pmap_drop_proof(src, edits):
    """4.34 `ProbabilityMeasure.map ν f` takes no measurability proof: drop `….aemeasurable` after a named `(f := g)`."""
    code = in_code(src)   # edits happen after m.start(), so earlier offsets stay valid
    for m in reversed(list(PMAP.finditer(src))):
        if not code(m.start()): continue
        i, named, spans = m.end(), False, []
        for _ in range(3):
            if (t := NAMED_F.match(src, i)):
                d, k = 0, src.index("(", i)
                for k in range(k, len(src)):
                    d += src[k] == "("; d -= src[k] == ")"
                    if d == 0: break
                named, i = True, k + 1
                continue
            a = parse_arg(src, i, m.start())
            if not a: break
            spans.append((i, a[1], src[a[0]:a[1]]))
            i = a[1]
            if named and re.search(r"\.aemeasurable\)*$", spans[-1][2]):
                src = src[:spans[-1][0]] + src[spans[-1][1]:]
                edits.append({"kind": "pmap_drop_proof", "offset": m.start()})
                break
    return src


def apply(src, rules):
    edits, ambiguous = [], []
    def fix_imports(m):
        mod = m.group(2)
        if mod in rules.modules:
            edits.append({"kind": "module", "old": mod, "new": rules.modules[mod]})
            return m.group(1) + rules.modules[mod]
        return m.group(0)
    src = IMPORT.sub(fix_imports, src)
    opened = opened_namespaces(src)   # apply_args and the main pass use the position-aware scoped_opens
    local = set(re.findall(r"^\s*(?:@\[[^\]]*\]\s*)?(?:private |protected |noncomputable )*(?:theorem|lemma|def|abbrev|instance)\s+(?:_root_\.)?(?:[\w']+\.)*([\w']+)", src, re.M))
    src = apply_args(src, rules, opened, edits)
    for _ in range(2):   # nested calls of head-renaming rules (e.g. coeff inside coeff)
        prev, src = src, apply_args(src, rules, opened, edits, kinds=("swap2", "app1"))
        if src == prev: break
    if rules.tfae_shift: src = shift_tfae(src, edits)
    if rules.tfae_shift: src = permute_mk_out(src, edits)
    if rules.tfae_shift: src = dot_natcast(src, edits)
    if rules.tfae_shift: src = pmap_drop_proof(src, edits)
    if rules.tfae_shift: src = coeff_zero_pointwise(src, edits)
    if rules.tfae_shift: src = ddx_ring_named(src, edits)
    at = scoped_opens(src)
    out, last = [], 0
    for s, e in code_spans(src):
        for m in IDENT.finditer(src, s, e):
            tok = m.group(0)
            opened = at(m.start())
            if "." not in tok and tok in local: continue
            new, amb = rules.rewrite_ident(tok, opened)
            if (not new or new == tok) and not amb and tok.count(".") >= 1 and tok.rsplit(".", 1)[1] in PROOF_SUFFIX:
                base, suf = tok.rsplit(".", 1)
                if "." in base or base not in local:
                    nb, _ = rules.rewrite_ident(base, opened)
                    if nb and nb != base: new = nb + "." + suf   # e.g. `EMetric.mem_ball.mpr`
            if new and new != tok and "." not in tok and m.start() > 0 and src[m.start() - 1] == ".":
                continue   # field projection: dot-notation resolves by the receiver's type, not by `open`
            if new and new != tok and tok in TACTIC_WORDS and re.search(r"(?:^|\bby|[;·]|<;>)\s*$", src[src.rfind("\n", 0, m.start()) + 1:m.start()]):
                continue   # a tactic keyword (e.g. `induction n with`), not a constant
            if new and new != tok and src[src.rfind("\n", 0, m.start()) + 1:m.start()] == "" and src[m.end():m.end() + 1] in ("\n", ""):
                continue   # a bare word alone on its line is a command keyword (e.g. `module`)
            if new and new != tok and tok.rsplit(".", 1)[-1][:1].islower() and new.rsplit(".", 1)[-1][:1].isupper():
                continue   # term renamed to a type (e.g. `stdSimplex` -> `Convexity.StdSimplex`)
            if new and new != tok:
                if new.rsplit(".", 1)[-1] in local and not new.startswith("_root_."): new = "_root_." + new
                out.append(src[last:m.start()]); out.append(new); last = m.end()
                edits.append({"kind": "constant", "old": tok, "new": new, "offset": m.start()})
            elif amb:
                ambiguous.append({"tok": tok, "candidates": amb, "offset": m.start()})
    out.append(src[last:])
    return "".join(out), edits, ambiguous

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rules", required=True)
    ap.add_argument("--kinds", default="removed_alias,new_deprecation,type_match")
    ap.add_argument("--out-dir")
    ap.add_argument("files", nargs="+")
    a = ap.parse_args()
    rules = Rules(a.rules, set(a.kinds.split(",")))
    for f in a.files:
        src = open(f, newline="").read()
        new, edits, amb = apply(src, rules)
        dst = os.path.join(a.out_dir, os.path.basename(f)) if a.out_dir else f
        if a.out_dir:
            os.makedirs(a.out_dir, exist_ok=True)
        if new != src or a.out_dir:
            write_atomic(dst, new)
        print(json.dumps({"file": f, "out": dst, "edits": edits, "ambiguous": amb}))

if __name__ == "__main__":
    main()
