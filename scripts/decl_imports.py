import hashlib
"""Add imports for declarations that moved to modules no longer imported (from 'Unknown identifier' errors)."""
import gzip, os, re

UNK = re.compile(r"Unknown (?:identifier|constant) `([^`]+)`")


def load(rules_dir):
    from apply_rules import rule_versions
    p = os.path.join(rules_dir, f"decl2mod-{rule_versions(rules_dir)[1]}.tsv.gz")
    if not os.path.exists(p):
        return None
    with gzip.open(p, "rt") as f:
        return dict(l.rstrip("\n").split("\t", 1) for l in f if "\t" in l)


HEADER_IMPORT = re.compile(r"\s*(?:public\s+)?(?:meta\s+)?import\s+(?:all\s+)?(\S+)")


def header(text):
    """(index of the header's last line -- `module`, `prelude` or an import -- or -1, imported modules,
    whether the file is a `module`). The header ends at the first other command; comments are skipped."""
    from apply_rules import mask_noncode
    last, mods, module = -1, set(), False
    for k, l in enumerate(mask_noncode(text).split("\n")):
        s = l.strip()
        if not s:
            continue
        if s == "module" or s == "prelude":
            module = module or s == "module"
            last = k
            continue
        m = HEADER_IMPORT.match(l)
        if not m:
            break
        mods.add(m.group(1)); last = k
    return last, mods, module


def add(text, errs, idx):
    if not idx:
        return text, []
    opened = [n for l in re.findall(r"^\s*open (?:scoped )?([^\n]+)", text, re.M)
              for n in l.split() if n[:1].isupper()]
    i, have, module = header(text)
    need = []
    for e in errs:
        for x in UNK.findall(e if isinstance(e, str) else str(e.get("msg", ""))):
            x = x.removeprefix("_root_.")
            mod = next((idx[c] for c in [x] + [f"{o}.{x}" for o in opened] if c in idx), None)
            if mod and mod not in have and mod not in need:
                need.append(mod)
    if not need:
        return text, []
    lines = text.split("\n")
    pub = "public " if module else ""   # a module's statements may only use public imports
    lines[i + 1:i + 1] = [f"{pub}import {m}" for m in need]
    return "\n".join(lines), need


NOGOALS = re.compile(r"^(\d+):(\d+): No goals to be solved")


def _earlier_block_error(lines, errs, i, ind):
    """An error earlier in the same tactic block: its recovery, not 4.34, may have closed the goal."""
    bad = {int(m.group(1)) - 1 for e in errs if isinstance(e, str) and not NOGOALS.match(e)
           for m in [re.match(r"^(\d+):\d+: ", e)] if m}
    for j in range(i - 1, -1, -1):
        l = lines[j]
        if not l.strip():
            continue
        d = len(l) - len(l.lstrip())
        if d < ind:
            return False
        if d == ind and j in bad:
            return True
    return False


def drop_no_goals(text, errs):
    """Delete one-line tactics that now fail with 'No goals' (4.34's convert/simp close more goals)."""
    lines = text.split("\n")
    drop, cut = set(), {}
    for e in errs:
        m = NOGOALS.match(e if isinstance(e, str) else "")
        if not m:
            continue
        i = int(m.group(1)) - 1
        if not 0 <= i < len(lines) or not lines[i].strip():
            continue
        ind = len(lines[i]) - len(lines[i].lstrip())
        head, tail = lines[i][:int(m.group(2))].rstrip(), lines[i][int(m.group(2)):]
        if int(m.group(2)) > ind and head.endswith(";") and not head.endswith("<;"):
            if all(tail.count(a) == tail.count(b) for a, b in ("()", "[]", "{}", "⟨⟩")):
                cut[i] = head[:-1].rstrip()
            continue
        nxt = next((l for l in lines[i + 1:] if l.strip()), "")
        if len(nxt) - len(nxt.lstrip()) > ind or _earlier_block_error(lines, errs, i, ind):
            continue
        if any(lines[i].count(a) != lines[i].count(b) for a, b in ("()", "[]", "{}", "⟨⟩")):
            continue
        drop.add(i)
    if not drop and not cut:
        return text, []
    lines = [cut.get(k, l) for k, l in enumerate(lines)]
    return "\n".join(l for k, l in enumerate(lines) if k not in drop), sorted(k + 1 for k in drop | set(cut))


DUP = re.compile(r"^(\d+):\d+: .*`([^`]+)` has already been declared")


def drop_dup_decls(text, errs, idx):
    """Delete local backports of declarations Mathlib now provides under the same name."""
    lines = text.split("\n")
    cut = []
    for e in errs:
        m = DUP.match(e if isinstance(e, str) else "")
        if not m or m.group(2).removeprefix("_root_.") not in idx:
            continue
        i = int(m.group(1)) - 1
        if not 0 <= i < len(lines) or lines[i][:1].isspace():
            continue
        s = i
        while s > 0 and (lines[s - 1].startswith("@[") or lines[s - 1].rstrip().endswith("-/")
                         or re.match(r"(?:omit|include|open|set_option|variable|attribute)\b.*\bin\s*$", lines[s - 1])):
            if lines[s - 1].rstrip().endswith("-/"):
                j = s - 1
                while j > 0 and "/-" not in lines[j]:
                    j -= 1
                if not lines[j].lstrip().startswith("/--"):
                    break
                s = j + 1
            s -= 1
        t = i + 1
        while t < len(lines) and (not lines[t].strip() or lines[t][:1].isspace()):
            t += 1
        cut.append((s, t))
    if not cut:
        return text, []
    drop = {k for s, t in cut for k in range(s, t)}
    return "\n".join(l for k, l in enumerate(lines) if k not in drop), sorted(s + 1 for s, _ in cut)


BADALT = re.compile(r"^(\d+):\d+: Invalid alternative name `[^`]+`: There are no unhandled alternatives")


def drop_bad_alts(text, errs):
    """Delete induction/cases alternatives the 4.34 eliminator no longer has (e.g. `| zero` for TensorProduct)."""
    lines = text.split("\n")
    drop = set()
    for e in errs:
        m = BADALT.match(e if isinstance(e, str) else "")
        if not m:
            continue
        i = int(m.group(1)) - 1
        if not 0 <= i < len(lines) or not lines[i].lstrip().startswith("|"):
            continue
        ind = len(lines[i]) - len(lines[i].lstrip())
        t = i + 1
        while t < len(lines) and lines[t].strip() and len(lines[t]) - len(lines[t].lstrip()) > ind:
            t += 1
        drop.update(range(i, t))
    if not drop:
        return text, []
    return "\n".join(l for k, l in enumerate(lines) if k not in drop), sorted(k + 1 for k in drop)


def arg_span(line, col):
    """(start, end) of the term argument starting at col: a bracketed group or a dotted identifier."""
    i = col
    while i < len(line) and line[i] == " ":
        i += 1
    if i >= len(line):
        return None
    if line[i] in "([":
        d = 0
        for k in range(i, len(line)):
            d += line[k] in "([{"
            d -= line[k] in ")]}"
            if d == 0:
                return i, k + 1
        return None
    m = re.compile(r"[\w.'⇑]+").match(line, i)
    return (i, m.end()) if m else None


MAPAEM = re.compile(r"^(\d+):(\d+): Application type mismatch: The argument\s+.+?\s+has type\s+AEMeasurable (.+?) \?m\.\d+\s+of sort .*?in the application\s+\S*map\b", re.S)


def fix_map_aemeasurable(text, errs):
    """4.34 `Measure.map` takes the function, not `hf.aemeasurable`: `μ.map hX.aemeasurable` → `μ.map (X)`."""
    lines = text.split("\n")
    hits = []
    for e in errs:
        m = MAPAEM.match(e if isinstance(e, str) else "")
        if m:
            hits.append((int(m.group(1)) - 1, int(m.group(2)), re.sub(r"\s+", " ", m.group(3)).strip()))
    done = []
    for ln, col, fn in sorted(hits, reverse=True):
        if not 0 <= ln < len(lines):
            continue
        a = arg_span(lines[ln], col)
        if not a:
            continue
        suf = re.match(r"(?:\.[\w']+)+", lines[ln][a[1]:])
        if suf:
            a = (a[0], a[1] + suf.end())
        if "?m" in fn or re.search(r"\(f\s*:=", lines[ln][:a[0]]) or (
                not lines[ln][:a[0]].strip() and ln > 0 and re.search(r"\(f\s*:=[^()]*\)\s*$", lines[ln - 1])):
            rest = lines[ln][:a[0]].rstrip(" \t") + lines[ln][a[1]:]
            if rest.strip():
                lines[ln] = rest
            else:
                del lines[ln]
        else:
            lines[ln] = lines[ln][:a[0]] + f"({fn})" + lines[ln][a[1]:]
        done.append(ln + 1)
    return "\n".join(lines), sorted(done)



PMAPEXTRA = re.compile(r"^(\d+):(\d+): Type mismatch\s+\(\S+\.map .+?\) \?m\.\d+\s+has type\s+(?:NNReal|ℝ≥0)\s+but is expected to have type\s+ProbabilityMeasure", re.S)


IPM = re.compile(r"^(\d+):\d+: failed to synthesize instance of type class\s+IsProbabilityMeasure\b")
IPM_NEW = ("by first | infer_instance | (show IsProbabilityMeasure (Measure.map _ _); infer_instance)"
           " | (show IsProbabilityMeasure (MeasureTheory.Measure.map _ _); infer_instance)")


def ipm_unfold(text, errs):
    """4.34: `instance : IsProbabilityMeasure D := inferInstance` no longer sees through `def D := μ.map f`."""
    lines = text.split("\n")
    done = []
    for e in errs:
        m = IPM.match(e if isinstance(e, str) else "")
        if not m:
            continue
        ln = int(m.group(1)) - 1
        if 0 <= ln < len(lines) and lines[ln].strip() == "inferInstance":
            lines[ln] = lines[ln].replace("inferInstance", IPM_NEW)
            done.append(ln + 1)
    return "\n".join(lines), done


def drop_pmap_proof(text, errs):
    """4.34 `ProbabilityMeasure.map ν f` takes no measurability proof: drop the extra arg after `.map (f := g)` / `.map g`."""
    lines = text.split("\n")
    done = []
    for ln, col in sorted({(int(m.group(1)) - 1, int(m.group(2))) for e in errs
                           for m in [PMAPEXTRA.match(e if isinstance(e, str) else "")] if m}, reverse=True):
        if not 0 <= ln < len(lines):
            continue
        line = lines[ln]
        k = line.find(".map", col)
        if k < 0:
            continue
        i = k + 4
        while i < len(line) and line[i] == " ":
            i += 1
        f = arg_span(line, i)
        if not f:
            continue
        j = f[1]
        while j < len(line) and line[j] == " ":
            j += 1
        h = arg_span(line, j)
        if not h or line[h[0]] not in "(":
            continue
        lines[ln] = line[:f[1]] + line[h[1]:]
        done.append(ln + 1)
    return "\n".join(lines), done

PMAPFUN = re.compile(r"^(\d+):(\d+): Application type mismatch: The argument\s+\S.*?\s+has type\s+(?:AE)?Measurable "
                     r"(\S+|\([^\n]*?\)) \S+\s+of sort `Prop` but is expected to have type\s+[^\n]*→.*?in the application\s+[^\n]*\.map\b", re.S)


def pmap_proof_to_fun(text, errs):
    """4.34 `ProbabilityMeasure.map ν f` takes the function, not `hf : (AE)Measurable f`: pass `f` itself."""
    lines = text.split("\n")
    done = []
    for e in errs:
        m = PMAPFUN.match(e if isinstance(e, str) else "")
        if not m or "?" in m.group(3):
            continue
        ln, col, f = int(m.group(1)) - 1, int(m.group(2)), m.group(3)
        if not 0 <= ln < len(lines) or ".map" not in lines[ln][:col]:
            continue
        a = arg_span(lines[ln], col)
        if not a or a[0] != col:
            continue
        lines[ln] = lines[ln][:a[0]] + f + lines[ln][a[1]:]
        done.append(ln + 1)
    return "\n".join(lines), done

ISWF = re.compile(r"^(\d+):(\d+): failed to synthesize instance of type class\s+IsWellFounded\b")


def wf_of_wellorder(text, errs):
    """4.34 `IsWellOrder` no longer provides an `IsWellFounded` instance (it has its own `wf` field):
    `IsWellFounded.wf` the compiler cannot synthesize becomes `IsWellOrder.wf`."""
    lines = text.split("\n")
    done = []
    for e in errs:
        m = ISWF.match(e if isinstance(e, str) else "")
        if not m:
            continue
        ln, col = int(m.group(1)) - 1, int(m.group(2))
        if not 0 <= ln < len(lines):
            continue
        k = lines[ln].find("IsWellFounded.wf", col)
        if k < 0 or k > col + 1 or re.match(r"[\w']", lines[ln][k + 16:k + 17]):
            continue
        lines[ln] = lines[ln][:k] + "IsWellOrder.wf" + lines[ln][k + 16:]
        done.append(ln + 1)
    return "\n".join(lines), done

BIFINST = re.compile(r"^(\d+):(\d+): failed to synthesize instance of type class\s+.*?\bbif (?:true|false) then", re.S)


def dsimp_cond(text, errs):
    """4.34 `dsimp [f]` no longer reduces `bif true/false then ..`: add `cond` to the simp set."""
    lines = text.split("\n")
    done = []
    for ln in sorted({int(m.group(1)) - 1 for e in errs for m in [BIFINST.match(e if isinstance(e, str) else "")] if m}):
        if not 0 <= ln < len(lines):
            continue
        m = re.search(r"\b(?:dsimp|simp)(?: only)? \[([^\]]*)\]", lines[ln])
        if m and "cond" not in re.split(r"[,\s]+", m.group(1)):
            lines[ln] = lines[ln][:m.end(1)] + ", cond" + lines[ln][m.end(1):]
            done.append(ln + 1)
    return "\n".join(lines), done


RWPIADD = re.compile(r"^(\d+):(\d+): Tactic `rewrite` failed: Did not find an occurrence of the pattern.*?in the target expression\s+(.*?)\n\n", re.S)


def rw_pi_add_apply(text, errs):
    """4.34 `coeff_add` gives `(p.coeff + q.coeff) d`: put `Pi.add_apply` first in the failing rewrite."""
    lines = text.split("\n")
    done = []
    for e in errs:
        m = RWPIADD.match(e if isinstance(e, str) else "")
        if not m or not re.search(r"\.coeff \+", m.group(3)):
            continue
        ln = int(m.group(1)) - 1
        if not 0 <= ln < len(lines):
            continue
        if "Pi.add_apply, " in lines[ln]:
            if "(?f + ?g) ?i" in e:
                lines[ln] = lines[ln].replace("Pi.add_apply, ", "Finsupp.add_apply, ", 1)
                done.append(ln + 1)
            continue
        if "Finsupp.add_apply" in lines[ln]:
            continue
        k = re.search(r"\b(e?rw|rewrite|simp only) \[", lines[ln])
        if k:
            lines[ln] = lines[ln][:k.end()] + "Pi.add_apply, " + lines[ln][k.end():]
            done.append(ln + 1)
    return "\n".join(lines), done


IDEALDOT = re.compile(r"^(\d+):(\d+): Invalid field `([\w']+)`: The environment does not contain `Submodule\.[\w']+`.*?of type `Submodule (\S+|\(.+?\)) \4`", re.S)


def ideal_dot(text, errs):
    """4.34 elaborates some ideals as `Submodule R R`, breaking `I.f` for `Ideal.f`: `I.f` -> `(Ideal.f I)`."""
    lines = text.split("\n")
    done = []
    for e in errs:
        m = IDEALDOT.match(e if isinstance(e, str) else "")
        if not m:
            continue
        ln, fld = int(m.group(1)) - 1, m.group(3)
        if not 0 <= ln < len(lines):
            continue
        l = lines[ln]
        k = l.find("." + fld)
        while k >= 0 and re.match(r"[\w']", l[k + 1 + len(fld):k + 2 + len(fld)] or " "):
            k = l.find("." + fld, k + 1)
        if k < 0:
            continue
        j = k
        while True:
            if j > 0 and l[j - 1] == ")":
                d = 0
                for j in range(j - 1, -1, -1):
                    d += (l[j] == ")") - (l[j] == "(")
                    if d == 0:
                        break
                if d:
                    break
            else:
                t = re.search(r"[\w'][\w'.]*$", l[:j])
                if not t:
                    break
                j = t.start()
            if j > 0 and l[j - 1] == ".":
                j -= 1
                continue
            break
        recv = l[j:k]
        if not recv or recv.startswith("."):
            continue
        lines[ln] = l[:j] + f"(Ideal.{fld} {recv})" + l[k + 1 + len(fld):]
        done.append(ln + 1)
    return "\n".join(lines), done


NATCAST1 = re.compile(r"^(\d+):(\d+): Type mismatch\s+fun f_zero_le f_one =>\s+IsNonarchimedean\.apply_natCast_le_one ")


def natcast_le_one_args(text, errs):
    """4.34 `IsNonarchimedean.apply_natCast_le_one` takes `f 0 ≤ f 1` and `f 1 = 1` first: supply them."""
    lines = text.split("\n")
    done = []
    for e in errs:
        m = NATCAST1.match(e if isinstance(e, str) else "")
        if not m:
            continue
        ln = int(m.group(1)) - 1
        if 0 <= ln < len(lines) and re.search(r"\bapply_natCast_le_one\s*$", lines[ln]):
            lines[ln] = lines[ln].rstrip() + " (by simp) (by simp)"
            done.append(ln + 1)
    return "\n".join(lines), done


def simp_coeff_ident(text, errs):
    """4.34 `open MvPolynomial` no longer provides `coeff` (now `AddMonoidAlgebra.coeff`): qualify it in simp lists."""
    lines = text.split("\n")
    done = []
    for ln in _errlines(errs, r"Unknown identifier `coeff`"):
        if not 0 <= ln < len(lines):
            continue
        m = re.search(r"\b(?:simp|simp only|simp_rw|rw|dsimp)(?:\s+only)? \[([^\]]*)\]", lines[ln])
        if not m:
            continue
        body = re.sub(r"(?<![\w'.])coeff(?![\w'.])", "AddMonoidAlgebra.coeff", m.group(1))
        if body != m.group(1):
            lines[ln] = lines[ln][:m.start(1)] + body + lines[ln][m.end(1):]
            done.append(ln + 1)
    return "\n".join(lines), done


PAIRCOMM = re.compile(r"^(\d+):(\d+): Application type mismatch: The argument\s+.+?\s+has type\s+∀ \w+ ∈ .+?, ∀ \w+ ∈ .+?, \w+ \* \w+ = \w+ \* \w+\s+but is expected to have type\s+.+?\.Pairwise Commute", re.S)


def fix_pairwise_commute(text, errs):
    """4.34 commutativity lemmas take `s.Pairwise Commute`: wrap a `∀ a ∈ s, ∀ b ∈ s, a * b = b * a` proof."""
    lines = text.split("\n")
    done = []
    hits = sorted({(int(m.group(1)) - 1, int(m.group(2))) for e in errs
                   for m in [PAIRCOMM.match(e if isinstance(e, str) else "")] if m}, reverse=True)
    for ln, col in hits:
        if not 0 <= ln < len(lines):
            continue
        a = arg_span(lines[ln], col)
        if not a:
            continue
        arg = lines[ln][a[0]:a[1]]
        lines[ln] = lines[ln][:a[0]] + f"(fun a ha b hb _ => {arg} a ha b hb)" + lines[ln][a[1]:]
        done.append(ln + 1)
    return "\n".join(lines), sorted(done)


NECOMM = re.compile(r"^(\d+):(\d+): Type mismatch\s+(.+?)\s+has type\s+(?:.+? \* .+? = .+? \* .+?|Commute .+?)\s+but is expected to have type\s+.+? ≠ .+? →\s+Commute ", re.S)


def fix_ne_commute(text, errs):
    """4.34 `Pairwise`-style commutativity goals take `a ≠ b →`: `h ℓ ℓ'` → `(fun _ => h ℓ ℓ')`."""
    lines = text.split("\n")
    done = []
    for e in sorted(errs, key=lambda e: [int(x) for x in re.findall(r"^\d+|(?<=:)\d+", e)[:2]] if isinstance(e, str) else [0], reverse=True):
        m = NECOMM.match(e if isinstance(e, str) else "")
        if not m:
            continue
        ln, col, term = int(m.group(1)) - 1, int(m.group(2)), re.sub(r"\s+", " ", m.group(3))
        if 0 <= ln < len(lines):
            k = re.compile(r"(?:exact|refine|apply) ").match(lines[ln], col)
            col = k.end() if k else col
        if 0 <= ln < len(lines) and lines[ln][col:col + len(term)] == term:
            lines[ln] = lines[ln][:col] + f"(fun _ => {term})" + lines[ln][col + len(term):]
            done.append(ln + 1)
        elif 0 <= ln < len(lines) and (k := re.compile(r"\s*exact (.+?)\s*$").match(lines[ln])) and k.start(1) == col:
            t, tail = k.group(1), ""
            while t.endswith(")") and t.count(")") > t.count("("):
                t, tail = t[:-1].rstrip(), ")" + tail
            if t.count("(") == t.count(")"):
                lines[ln] = lines[ln][:col] + f"(fun _ => {t})" + tail
                done.append(ln + 1)
    return "\n".join(lines), sorted(done)


BADNAMED = re.compile(r"^(\d+):(\d+): Invalid argument name `([^`]+)` for function")

NAMED_RENAMES = {"toComplL": {"𝕜": "S", "E": "α"}}


def drop_bad_named_args(text, errs):
    """Delete `(x := e)` arguments whose parameter no longer exists in 4.34."""
    lines = text.split("\n")
    done = []
    hits = sorted({(int(m.group(1)) - 1, int(m.group(2)), m.group(3)) for e in errs
                   for m in [BADNAMED.match(e if isinstance(e, str) else "")] if m}, reverse=True)
    for ln, col, name in hits:
        if not 0 <= ln < len(lines) or not lines[ln][col:].startswith(f"({name} :="):
            continue
        fn = next((f for f in NAMED_RENAMES if re.search(rf"\b{f}\b", lines[ln][:col])), None)
        if fn and name in NAMED_RENAMES[fn]:
            seg = lines[ln][lines[ln].rfind(fn, 0, col):]
            for k, v in NAMED_RENAMES[fn].items():
                seg = seg.replace(f"({k} :=", f"({v} :=")
            lines[ln] = lines[ln][:lines[ln].rfind(fn, 0, col)] + seg
            done.append(ln + 1)
            continue
        a = arg_span(lines[ln], col)
        if not a:
            continue
        end = a[1] + (1 if lines[ln][a[1]:a[1] + 1] == " " else 0)
        st = a[0] - (1 if end == a[1] and lines[ln][a[0] - 1:a[0]] == " " else 0)
        lines[ln] = lines[ln][:st] + lines[ln][end:]
        done.append(ln + 1)
    return "\n".join(lines), sorted(done)


TCTIMEOUT = re.compile(r"\(deterministic\) timeout at `(typeclass|whnf|isDefEq|elaborator)`")


def bump_heartbeats(text, errs):
    """4.34 instance search is slower on some files: raise the per-file heartbeat limits once."""
    if "synthInstance.maxHeartbeats 400000" in text or not any(TCTIMEOUT.search(e) for e in errs if isinstance(e, str)):
        return text, []
    lines = text.split("\n")
    i = max((k for k, l in enumerate(lines) if re.match(r"(?:public\s+)?(?:meta\s+)?import\s|module\s*$", l)), default=-1)
    opts = ["", "set_option synthInstance.maxHeartbeats 400000"]
    if not re.search(r"^set_option maxHeartbeats \d+\s*$", text, re.M):
        opts.append("set_option maxHeartbeats 400000")
    lines[i + 1:i + 1] = opts
    return "\n".join(lines), [i + 2]


UNKID = re.compile(r"^(\d+):(\d+): Unknown (?:identifier|constant) `([^`]+)`")
_suffix = {}


def requalify_unknown(text, errs, idx):
    """Declarations moved to another namespace: `Monoidal.foo` → `NewNs.Monoidal.foo` when the suffix is unique."""
    if not idx:
        return text, []
    if not _suffix:
        for n in idx:
            parts = n.split(".")
            for k in range(1, min(len(parts), 4)):
                _suffix.setdefault(".".join(parts[-k:]), []).append(n)
    lines = text.split("\n")
    done = []
    hits = sorted({(int(m.group(1)) - 1, int(m.group(2)), m.group(3)) for e in errs
                   for m in [UNKID.match(e if isinstance(e, str) else "")] if m}, reverse=True)
    for ln, col, name in hits:
        name = name.removeprefix("_root_.")
        cands = [c for c in _suffix.get(name, []) if c != name]
        if len(cands) > 1:
            opened = {w for o in re.findall(r"^\s*open\s+(?:scoped\s+)?([^\n]*)", text, re.M) for w in o.split()}
            cands = [c for c in cands if c[:-len(name) - 1] in opened] or cands
        if len(cands) > 1:
            cands = [c for c in cands if re.search(rf"\b{re.escape(c[:-len(name) - 1])}\b", text)] or cands
        if len(cands) > 1:
            for o in reversed(re.findall(r"^\s*open\s+(?:scoped\s+)?([^\n]*)", "\n".join(lines[:ln]), re.M)):
                near = [c for c in cands if c[:-len(name) - 1] in o.split()]
                if near:
                    cands = near
                    break
        if not cands and "." in name:
            ns, last = name.rsplit(".", 1)
            cands = [c for c in _suffix.get(last, []) if c != name and c.rsplit(".", 1)[0].startswith(ns)]
            k = min((c.count(".") for c in cands), default=0)
            cands = [c for c in cands if c.count(".") == k]
        if len(cands) != 1 or not 0 <= ln < len(lines):
            continue
        tok = next((t for t in (name, name.rsplit(".", 1)[-1]) if lines[ln][col:col + len(t)] == t), None)
        if not tok:
            continue
        lines[ln] = lines[ln][:col] + cands[0] + lines[ln][col + len(tok):]
        done.append(ln + 1)
    return "\n".join(lines), sorted(done)



NHDS_SHIM = """
/-- Lean 4.33.1 signature of `exists_subset_nhds_of_isCompact'` (4.34 takes `U ∈ 𝓝ˢ (⋂ i, V i)`). -/
private theorem exists_subset_nhds_of_isCompact'_v433 {X : Type*} {ι : Type*} [TopologicalSpace X]
    [Nonempty ι] {V : ι → Set X} (hV : Directed (· ⊇ ·) V) (hV_cpct : ∀ i, IsCompact (V i))
    (hV_closed : ∀ i, IsClosed (V i)) {U : Set X} (hU : ∀ x ∈ ⋂ i, V i, U ∈ nhds x) :
    ∃ i, V i ⊆ U :=
  exists_subset_nhds_of_isCompact' hV hV_cpct hV_closed (mem_nhdsSet_iff_forall.mpr hU)
"""
NHDS_CALL = re.compile(r"(?<![\w.'])exists_subset_nhds_of_isCompact'(?![\w'])")


def shim_nhds_compact(text, errs):
    """4.34 `exists_subset_nhds_of_isCompact'` takes `U ∈ 𝓝ˢ (⋂ i, V i)`: call a private shim with the 4.33 signature."""
    if "_v433" in text or not NHDS_CALL.search(text):
        return text, []
    lines = text.split("\n")
    calls = [k for k, l in enumerate(lines) if NHDS_CALL.search(l)]
    errl = {int(m.group(1)) - 1 for e in errs for m in [re.match(r"^(\d+):", e if isinstance(e, str) else "")] if m}
    if not any(c <= e <= c + 8 for c in calls for e in errl):
        return text, []
    for k in calls:
        lines[k] = NHDS_CALL.sub("exists_subset_nhds_of_isCompact'_v433", lines[k])
    i = header(text)[0]
    lines[i + 1:i + 1] = NHDS_SHIM.split("\n")
    return "\n".join(lines), [c + 1 for c in calls]


RWFAIL = re.compile(r"^(\d+):(\d+): Tactic `rewrite` failed: (?:Did not find an occurrence|Motive is not type correct)")


def rw_to_erw(text, errs):
    """4.34 wraps some APIs in reducible abbrevs (e.g. `PresheafOfModulesOfCommRing.map`) that `rw` can't see through: use `erw`."""
    lines = text.split("\n")
    done = []
    for e in errs:
        m = RWFAIL.match(e if isinstance(e, str) else "")
        if not m:
            continue
        ln, col = int(m.group(1)) - 1, int(m.group(2))
        if not 0 <= ln < len(lines):
            continue
        for back in range(4):
            if ln - back < 0:
                break
            l = lines[ln - back]
            end = col + 1 if back == 0 else len(l)
            k = max(l.rfind("rw [", 0, end), l.rfind("rewrite [", 0, end))
            if k >= 0 or (back and "]" in l):
                break
        ln -= back
        if k < 0 or (k > 0 and (l[k - 1].isalnum() or l[k - 1] == "_")):
            continue
        n = 7 if l.startswith("rewrite", k) else 2
        lines[ln] = l[:k] + "erw" + l[k + n:]
        d, j, c = 0, ln, k + 3
        while j < len(lines):
            for c in range(c, len(lines[j])):
                d += lines[j][c] == "["
                d -= lines[j][c] == "]"
                if d == 0 and lines[j][c] == "]":
                    break
            else:
                j, c = j + 1, 0
                continue
            break
        if j < len(lines):
            t = re.compile(r"(?:\s+at\s+[^;}\n]*?)?(?=\s*(?:$|[;})]|<;>))").match(lines[j], c + 1)
            if t and "try rfl" not in lines[j][t.end():t.end() + 16]:
                lines[j] = lines[j][:t.end()] + " <;> try rfl" + lines[j][t.end():]
        done.append(ln + 1)
    return "\n".join(lines), sorted(set(done))

COEFF_ADD = re.compile(r"(simpa?(?: only)?\s*\[[^\]]*\bAddMonoidAlgebra\.coeff_(add|zero|sub|neg))\b(?![^\]]*(?:Pi|Finsupp)\.\2_apply)")

RW_COEFF = re.compile(r"(\b(?:rw|rewrite|simp_rw)\s*\[[^\]]*\bAddMonoidAlgebra\.coeff_(add|zero|sub|neg))\b(?![^\]]*(?:Pi|Finsupp)\.\2_apply)")

def simp_coeff_add(text, errs):
    """4.34 `AddMonoidAlgebra.coeff_{add,zero,sub,neg}` are function equalities: simp lists also need `Pi.*_apply`."""
    lines = text.split("\n")
    errl = {int(m.group(1)) - 1 for e in errs for m in [re.match(r"^(\d+):", e if isinstance(e, str) else "")] if m}
    done = []
    for e in sorted(errl):
        for k in range(max(0, e - 3), min(len(lines), e + 16)):
            if k > e and re.match(r"(?:@\[|theorem |lemma |def |noncomputable |private |instance |end\b)", lines[k]):
                break
            if COEFF_ADD.search(lines[k]):
                lines[k] = COEFF_ADD.sub(r"\1, Finsupp.coe_\2, Pi.\2_apply", lines[k])
                done.append(k + 1)
            elif RW_COEFF.search(lines[k]):
                lines[k] = RW_COEFF.sub(r"\1, Finsupp.\2_apply", lines[k])
                done.append(k + 1)
    return "\n".join(lines), sorted(set(done))


AESM_LEMMA = r"(?:MeasureTheory\.)?eLpNorm_(?:eq_(?:eLpNorm'|lintegral_rpow_enorm_toReal)|nnreal(?:_pow)?_eq_lintegral)"
AESM_DISCH = "first | assumption | fun_prop | (apply_assumption) | measurability"



AESM_HAVE = re.compile(r"^(\s*)have\s+[\w'.]+\s*(?::[^=]*)?:=\s*(?:MeasureTheory\.)?eLpNorm_nnreal(?:_pow)?_eq_lintegral\b")


def supply_aesm_have(text, errs):
    """4.34 `eLpNorm_nnreal(_pow)_eq_lintegral` take `AEStronglyMeasurable f μ` after `hp`:
    append a discharger to `have h := eLpNorm_nnreal_pow_eq_lintegral ... hp`."""
    lines = text.split("\n")
    errl = sorted({int(m.group(1)) - 1 for e in errs for m in [re.match(r"^(\d+):", e if isinstance(e, str) else "")] if m})
    done = []
    for e in errl:
        for k in range(max(0, e - 2), min(len(lines), e + 80)):
            if k > e and re.match(r"(?:@\[|theorem |lemma |def |noncomputable |private |instance |end\b)", lines[k]):
                break
            m = AESM_HAVE.match(lines[k])
            if not m or k + 1 in done:
                continue
            ind = len(m.group(1))
            j = k
            while j + 1 < len(lines) and lines[j + 1].strip() and len(lines[j + 1]) - len(lines[j + 1].lstrip()) > ind:
                j += 1
            term = " ".join(l.strip() for l in lines[k:j + 1])
            term = term[term.index("eq_lintegral") + len("eq_lintegral"):]
            if "AEStronglyMeasurable" in term or "aestronglyMeasurable" in term or "(by first" in term:
                continue
            rest = re.sub(r"\((?:[^()]|\([^()]*\))*\)", lambda g: "" if re.match(r"\(\s*[\w'.]+\s*:=", g.group(0)) else "ARG", term)
            if len(re.findall(r"ARG|[\w'.]+", rest)) != 1:
                continue
            lines[j] = lines[j].rstrip() + f" (by {AESM_DISCH})"
            done.append(k + 1)
    return "\n".join(lines), sorted(done)


def disch_aesm(text, errs):
    """4.34 `eLpNorm` is `∞` off AEStronglyMeasurable, so its unfolding lemmas gained `hf`: discharge it."""
    lines = text.split("\n")
    errl = {int(m.group(1)) - 1 for e in errs for m in [re.match(r"^(\d+):", e if isinstance(e, str) else "")] if m}
    done = []
    for e in sorted(errl, reverse=True):
        for k in range(min(len(lines), e + 4) - 1, max(0, e - 3) - 1, -1):
            l = lines[k]
            h = re.match(r"\s*(simp_rw|simp only|rw|rewrite) \[\s*" + AESM_LEMMA + r"([^,\]]*)$", l)
            if h and k + 1 < len(lines):
                l = l.rstrip() + " " + lines[k + 1].strip()
                lines[k:k + 2] = [l]
            m = re.match(r"(\s*)(simp_rw|simp only|rw|rewrite) \[\s*(" + AESM_LEMMA + r"(?: [^,\]\n]*)?)(,\s*|\])(.*)$", l)
            if not m or k + 1 in done:
                continue
            ind, tac, lem, sep, rest = m.groups()
            if tac in ("simp_rw", "simp only"):
                new = [f"{ind}simp (disch := {AESM_DISCH}) only [{lem}]" + (re.search(r"\](\s+at [^;]*)$", rest).group(1) if sep == "]" and re.search(r"\](\s+at [^;]*)$", rest) else (rest if sep == "]" else ""))]
                if sep != "]":
                    at = re.search(r"\](\s+at [^;\n]*)\s*$", rest)
                    if at:
                        new[0] += at.group(1)
                    elif "]" not in rest:
                        continue
                    new.append(f"{ind}{tac} [{rest}")
                lines[k:k + 1] = new
            else:
                j, d = k, l.count("[") - l.count("]")
                while d > 0 and j + 1 < len(lines):
                    j += 1
                    d += lines[j].count("[") - lines[j].count("]")
                if d or AESM_DISCH in lines[j]:
                    continue
                lines[j] = lines[j] + f" <;> try ({AESM_DISCH})"
            done.append(k + 1)
    return "\n".join(lines), sorted(set(done))


def _errlines(errs, pat):
    return [(int(m.group(1)) - 1) for e in errs if isinstance(e, str) for m in [re.match(r"^(\d+):\d+: " + pat, e, re.S)] if m]


def drop_unknown_option(text, errs):
    """4.34 removed some options (e.g. `linter.style.commandStart`): drop `set_option X v [in]` for them."""
    lines = text.split("\n")
    done = []
    for e in errs:
        m = re.match(r"^(\d+):\d+: Unknown option `([\w.]+)`", e if isinstance(e, str) else "")
        if not m:
            continue
        ln, opt = int(m.group(1)) - 1, m.group(2)
        if not 0 <= ln < len(lines):
            continue
        new = re.sub(r"\bset_option\s+" + re.escape(opt) + r"\s+\S+(\s+in\b\s*)?", "", lines[ln], count=1)
        if new != lines[ln]:
            lines[ln] = "" if not new.strip() else new
            done.append(ln + 1)
    return "\n".join(lines), done


MEMLP_MUL = re.compile(r"^(\d+):(\d+): (?:Application type mismatch: The argument|Type mismatch)\s+[^\n]*\bMemLp\.mul\b")
DOT_IDENT = re.compile(r"[\w'!?]+(?:\.[\w'!?]+)*$")


def _memlp_operand(src, j):
    """End of one operand at j: a bracketed group or identifier, with trailing projections."""
    if j < len(src) and src[j] == "(":
        d = 0
        for k in range(j, len(src)):
            d += src[k] == "("
            d -= src[k] == ")"
            if d == 0:
                break
        else:
            return None
        j = k + 1
    else:
        m = re.compile(r"[\w'!?]+(?:\.[\w'!?]+)*").match(src, j)
        if not m:
            return None
        j = m.end()
    return re.compile(r"(?:\.[\w']+)*").match(src, j).end()


def memlp_mul_dot(text, errs):
    """4.34 `MemLp.mul` takes hφ before hf: rewrite 4.33 dot forms `hf.mul hφ` in the erroring term as `MemLp.mul hφ hf`."""
    lines = text.split("\n")
    done = []
    for e in sorted(errs, key=lambda e: [int(x) for x in re.findall(r"^(\d+):(\d+)", e if isinstance(e, str) else "0:0")[0]] if isinstance(e, str) and re.match(r"^\d+:\d+", e) else [0, 0], reverse=True):
        m = MEMLP_MUL.match(e if isinstance(e, str) else "")
        if not m:
            continue
        ln, col = int(m.group(1)) - 1, int(m.group(2))
        if not 0 <= ln < len(lines):
            continue
        ind = len(lines[ln]) - len(lines[ln].lstrip())
        last = ln
        while last + 1 < len(lines) and lines[last + 1].strip() and len(lines[last + 1]) - len(lines[last + 1].lstrip()) > ind:
            last += 1
        seg = "\n".join(lines[ln:last + 1])
        base, changed = col, False
        for k in sorted((x.start() for x in re.finditer(r"\.mul ", seg) if x.start() >= base), reverse=True):
            if seg[k - 1] == ")":
                d, a = 0, k - 1
                for a in range(k - 1, base - 1, -1):
                    d += seg[a] == ")"
                    d -= seg[a] == "("
                    if d == 0:
                        break
                if d:
                    continue
            else:
                r = DOT_IDENT.search(seg, base, k)
                if not r or r.group().split(".")[-1] == "MemLp":
                    continue
                a = r.start()
            end = _memlp_operand(seg, k + len(".mul "))
            if end is None:
                continue
            seg = seg[:a] + "(MeasureTheory.MemLp.mul " + seg[k + len(".mul "):end] + " " + seg[a:k] + ")" + seg[end:]
            changed = True
        if changed:
            lines[ln:last + 1] = seg.split("\n")
            done.append(ln + 1)
    return "\n".join(lines), done


def drop_omit(text, errs):
    """4.34 rejects `omit [inst] in` when the declaration uses that instance: drop the `omit ... in` line."""
    lines = text.split("\n")
    done = []
    for e in _errlines(errs, r"cannot omit referenced section variable"):
        for k in range(e, max(-1, e - 4), -1):
            if 0 <= k < len(lines) and re.match(r"\s*omit\b.*\bin\s*$", lines[k]):
                del lines[k]
                done.append(k + 1)
                break
    return "\n".join(lines), done


def unname_end(text, errs):
    """4.34: `end X` closing an unnamed section is an error; the hint says to delete the name."""
    lines = text.split("\n")
    done = []
    for e in _errlines(errs, r"Unexpected name `[^`]+` after `end`: The current section is unnamed"):
        if 0 <= e < len(lines) and re.match(r"\s*end\s+[\w'.]+\s*$", lines[e]):
            lines[e] = re.sub(r"(\s*end)\s+[\w'.]+\s*$", r"\1", lines[e])
            done.append(e + 1)
    return "\n".join(lines), done


def open_complex_order(text, errs):
    """4.34 needs `ComplexOrder` open for order instances on ℂ that the file used implicitly."""
    if "open scoped ComplexOrder" in text or not _errlines(errs, r"failed to synthesize instance of type class\s+\S*Order\S* ℂ\b"):
        return text, []
    lines = text.split("\n")
    i = header(text)[0]
    lines.insert(i + 1, "open scoped ComplexOrder")
    return "\n".join(lines), [i + 2]


def _proj_depth(e):
    """Number of `.1`/`.2` projections Lean already applied before the failing one (from the printed expression)."""
    m = re.search(r"The expression\s*\n\s*(.*?)\s*\nhas type", e, re.S)
    return len(re.findall(r"\.(?:1|2|left|right)", re.search(r"(?:\.(?:1|2|left|right))*$", m.group(1)).group(0))) if m else 0


MEMLP_PROJ = re.compile(r"^(\d+):(\d+): Invalid projection: .*?has type\s+WithTop\.LT \(eLpNorm", re.S)


def fix_memlp_proj(text, errs):
    """4.34 MemLp is `eLpNorm f p μ < ⊤`, not a conjunction: `h.1`/`h.2` become the MemLp accessors."""
    lines = text.split("\n")
    done = []
    for e in errs:
        m = MEMLP_PROJ.match(e if isinstance(e, str) else "")
        if not m:
            continue
        i, c = int(m.group(1)) - 1, int(m.group(2))
        if not 0 <= i < len(lines):
            continue
        l = lines[i]
        b = c
        if l[c:c + 1] == "(":
            d = 0
            for b in range(c, len(l)):
                d += (l[b] == "(") - (l[b] == ")")
                if d == 0:
                    b += 1
                    break
        else:
            t = re.compile(r"[\w'.\u2070-\u209f]+?(?=\.(?:1|2|left|right)\b)").match(l, c)
            if not t:
                continue
            b = t.end()
        for _ in range(_proj_depth(e)):
            q = re.compile(r"\.(?:1|2|left|right)\b").match(l, b)
            if not q:
                break
            b = q.end()
        p = re.compile(r"\.(1|2|left|right)\b").match(l, b)
        if not p:
            continue
        acc = ".aestronglyMeasurable" if p.group(1) in ("1", "left") else ".eLpNorm_lt_top"
        lines[i] = l[:b] + acc + l[p.end():]
        done.append(i + 1)
    return "\n".join(lines), done


MEMLP_ANON = re.compile(r"^(\d+):(\d+): Invalid `⟨\.\.\.⟩` notation: The expected type\s+WithTop\.LT \(eLpNorm")


HGL_ANON = re.compile(r"^(\d+):(\d+): Insufficient number of fields for `⟨...⟩` constructor: Constructor `ProbabilityTheory\.HasGaussianLaw\.mk` has 2 explicit field, but only 1 was provided")

def fix_hgl_anon(text, errs):
    """4.34 HasGaussianLaw gained an `aemeasurable` field (default `by fun_prop`): `⟨h⟩` -> `⟨by first | fun_prop | .., h⟩`."""
    lines = text.split("\n")
    hits = []
    for e in errs:
        m = HGL_ANON.match(e if isinstance(e, str) else "")
        if m:
            i, c = int(m.group(1)) - 1, int(m.group(2))
            if 0 <= i < len(lines) and lines[i][c:c + 1] == "⟨":
                hits.append((i, c))
    if not hits:
        return text, []
    for i, c in sorted(set(hits), reverse=True):
        lines[i] = lines[i][:c + 1] + "by first | fun_prop | exact (measurable_pi_apply _).aemeasurable | measurability, " + lines[i][c + 1:]
    return "\n".join(lines), hits


CDE_X = re.compile(r"^(\d+):(\d+): Application type mismatch: The argument\s+(\S+)\s+has type.*?expected to have type\s+AEMeasurable .*?in the application\s+(?:ProbabilityTheory\.)?condDistrib_ae_eq_of_measure_eq_compProd \3\b", re.S)

def fix_cde_x(text, errs):
    """4.34 `condDistrib_ae_eq_of_measure_eq_compProd` takes `hX : AEMeasurable X μ` instead of explicit `X`."""
    lines = text.split("\n")
    hits = []
    for e in errs:
        m = CDE_X.match(e if isinstance(e, str) else "")
        if not m:
            continue
        i, c, x = int(m.group(1)) - 1, int(m.group(2)), m.group(3)
        if 0 <= i < len(lines) and lines[i][c:c + len(x)] == x:
            hits.append((i, c, x))
    if not hits:
        return text, []
    for i, c, x in sorted(set(hits), reverse=True):
        lines[i] = lines[i][:c] + f"(X := {x}) (by fun_prop)" + lines[i][c + len(x):]
    return "\n".join(lines), hits


TC_EXPECTED = re.compile(r"^(\d+):(\d+): type class instance expected")
NOOP_INST = re.compile(r"^(\s*(?:·\s*)?)(?:haveI|letI|have)(?:\s+_?[\w']*)?\s*:=\s*inferInstance\s*$")

def drop_noop_inst(text, errs):
    """An untyped `haveI := inferInstance` (left after 4.34 made `isProbabilityMeasure_map` an instance) has no
    class to synthesize; drop the line."""
    lines = text.split("\n")
    hits = sorted({int(m.group(1)) - 1 for e in errs if (m := TC_EXPECTED.match(e if isinstance(e, str) else ""))
                   and 0 <= int(m.group(1)) - 1 < len(lines) and NOOP_INST.match(lines[int(m.group(1)) - 1])}, reverse=True)
    for i in hits:
        pre = NOOP_INST.match(lines[i]).group(1)
        if "·" in pre:
            lines[i] = pre + "skip"
        else:
            del lines[i]
    return ("\n".join(lines), hits) if hits else (text, [])


def fix_memlp_anon(text, errs):
    """4.34 MemLp is `eLpNorm f p μ < ⊤`: `⟨hmeas, hlt⟩ : MemLp ..` becomes `hlt` (`memLp_iff.mpr ?_` for a
    goal, so the old `eLpNorm .. < ⊤` proof that follows still sees that goal)."""
    lines = text.split("\n")
    done = []
    for e in errs:
        m = MEMLP_ANON.match(e if isinstance(e, str) else "")
        if not m:
            continue
        i, c = int(m.group(1)) - 1, int(m.group(2))
        src = "\n".join(lines[i:])
        if not 0 <= i < len(lines) or src[c:c + 1] != "⟨":
            continue
        d, comma = 0, None
        for k in range(c, len(src)):
            ch = src[k]
            d += ch in "⟨([{"
            d -= ch in "⟩)]}"
            if ch == "," and d == 1 and comma is None:
                comma = k
            if d == 0:
                break
        else:
            continue
        if comma is None:
            continue
        parts = _top_split(src[c + 1:k])
        last = parts[-1].strip()
        if last == "?_" or last.startswith("by"):
            last = "MeasureTheory.memLp_iff.mpr " + ("?_" if last == "?_" else "(" + last + ")")
        if len(parts) == 2:
            new = src[:c] + "(" + last + ")" + src[k + 1:]
        else:
            # flattened `⟨.., hmeas, hlt⟩` for a structure whose last field is `MemLp`
            new = src[:c] + "⟨" + ",".join(parts[:-2]) + ", " + last + "⟩" + src[k + 1:]
        lines = lines[:i] + new.split("\n")
        done.append(i + 1)
        break
    return "\n".join(lines), done


def _top_split(s):
    d, out, cur = 0, [], ""
    for ch in s:
        d += ch in "⟨([{"
        d -= ch in "⟩)]}"
        if ch == "," and d == 0:
            out.append(cur); cur = ""
        else:
            cur += ch
    return out + [cur]


def _top_comma(s):
    d = 0
    for ch in s:
        d += ch in "⟨([{"
        d -= ch in "⟩)]}"
        if ch == "," and d == 0:
            return True
    return False


ZERO_GOAL = re.compile(r"^(\d+):\d+: unsolved goals.*⊢ 0 \(", re.S)


def simp_mv_coeff_zero(text, errs):
    """4.34 `MvPolynomial.coeff_zero` is `coeff 0 = 0` as functions: simp also needs the zero-apply lemmas."""
    lines = text.split("\n")
    done = []
    for err in errs:
        m = ZERO_GOAL.match(err if isinstance(err, str) else "")
        if not m:
            continue
        e = int(m.group(1)) - 1
        for k in range(max(0, e - 3), min(len(lines), e + 16)):
            if k > e and re.match(r"(?:@\[|theorem |lemma |def |noncomputable |private |instance |end\b)", lines[k]):
                break
            if re.search(r"\b(?:MvPolynomial|AddMonoidAlgebra)\.coeff_zero\b", lines[k]) and "Finsupp.zero_apply" not in lines[k] \
                    and any("simp" in lines[j] for j in range(max(0, k - 3), k + 1)):
                lines[k] = re.sub(r"\b((?:MvPolynomial|AddMonoidAlgebra)\.coeff_zero)\b", r"\1, Pi.zero_apply, Finsupp.coe_zero, Finsupp.zero_apply", lines[k], count=1)
                done.append(k + 1)
                break
    return "\n".join(lines), done


RW_FAIL = re.compile(r"^(\d+):\d+: (?:\(deterministic\) timeout at `whnf`|Tactic `rewrite` failed|Did not find an occurrence|motive is not type correct)", re.S)


def rw_mv_coeff_pointwise(text, errs):
    """In `rw`, the 4.34 `AddMonoidAlgebra.coeff_add` (a function equality) does not match `coeff m (p + q)`;
    the deprecated `MvPolynomial.coeff_add` is still pointwise. Also undo an `erw ... <;> try rfl` retry there."""
    lines = text.split("\n")
    done = []
    for err in errs:
        m = RW_FAIL.match(err if isinstance(err, str) else "")
        if not m:
            continue
        e = int(m.group(1)) - 1
        for k in range(max(0, e - 2), min(len(lines), e + 3)):
            if "AddMonoidAlgebra.coeff_add" not in lines[k]:
                continue
            r = next((j for j in range(k, max(-1, k - 4), -1) if re.search(r"\b[er]?rw \[", lines[j])), None)
            if r is None:
                continue
            lines[k] = lines[k].replace("AddMonoidAlgebra.coeff_add", "MvPolynomial.coeff_add")
            if "erw [" in lines[r] and "<;> try rfl" in lines[k]:
                lines[r] = lines[r].replace("erw [", "rw [", 1)
                lines[k] = lines[k].replace(" <;> try rfl", "")
            done.append(k + 1)
            break
    return "\n".join(lines), sorted(set(done))


EDIAM = re.compile(r"^(\d+):(\d+): Type mismatch\s+Metric\.edist_le_ediam_of_mem\b.*?but is expected to have type\s+.*?≤ Metric\.ediam ([\w'.]+)\s*$", re.S)


def fix_ediam_set(text, errs):
    """4.34 `edist_le_ediam_of_mem` elaborates in the subtype; name the ambient set: `(s := U)`."""
    lines = text.split("\n")
    done = []
    for err in errs:
        m = EDIAM.match(err if isinstance(err, str) else "")
        if not m:
            continue
        i, c, u = int(m.group(1)) - 1, int(m.group(2)), m.group(3)
        if not 0 <= i < len(lines) or not lines[i].startswith("Metric.edist_le_ediam_of_mem", c):
            continue
        k = c + len("Metric.edist_le_ediam_of_mem")
        lines[i] = lines[i][:k] + f" (s := {u})" + lines[i][k:]
        done.append(i + 1)
    return "\n".join(lines), done


def _lean_args(s, i, n):
    """n simple application arguments (identifiers or bracketed groups) of s from offset i."""
    out = []
    while len(out) < n:
        while i < len(s) and s[i] in " \t":
            i += 1
        if i >= len(s):
            return None
        if s[i] in "([":
            d, k = 0, i
            for k in range(i, len(s)):
                d += s[k] in "([{"
                d -= s[k] in ")]}"
                if d == 0:
                    break
            else:
                return None
            out.append(s[i:k + 1])
            i = k + 1
        else:
            m = re.compile(r"[\w'.\u2070-\u209f\u0370-\u03ff]+").match(s, i)
            if not m:
                return None
            out.append(m.group(0))
            i = m.end()
    return out


def fix_memlp_refine(text, errs):
    """4.34 MemLp is `eLpNorm f p μ < ⊤`: a `refine ⟨?_, ?_⟩` split into measurability and bound keeps both goals
    through a lambda, so the bound goal is the bare `eLpNorm` inequality."""
    lines = text.split("\n")
    done = []
    for e in sorted({int(m.group(1)) - 1 for x in errs if isinstance(x, str) for m in [re.match(r"^(\d+):\d+: ", x)] if m}):
        for k in range(e, max(-1, e - 40), -1):
            if re.match(r"\s*refine ⟨\?_, \?_⟩\s*$", lines[k]):
                j = k - 1
                while j >= 0 and not lines[j].strip():
                    j -= 1
                h = lines[j] if j >= 0 else ""
                mm = re.search(r"\bMemLp\b", h)
                if not (mm and h.rstrip().endswith(":= by")):
                    break
                a = _lean_args(h, mm.end(), 3)
                if not a:
                    break
                f, p, mu = a
                ind = lines[k][:len(lines[k]) - len(lines[k].lstrip())]
                bl = [q for q in range(k + 1, min(len(lines), k + 200))
                      if lines[q].startswith(ind + "· ")
                      or (lines[q].strip() and not lines[q].startswith(ind + " ") and not lines[q].startswith(ind + "·"))]
                if len(bl) >= 2 and all(lines[q].startswith(ind + "· ") for q in bl[:2]):
                    b1, b2 = bl[:2]
                    lines[b1] = ind + "  " + lines[b1][len(ind) + 2:]
                    lines[k] = f"{ind}have hmemlp_ae : MeasureTheory.AEStronglyMeasurable {f} {mu} := by"
                    lines.insert(b2, f"{ind}refine MeasureTheory.memLp_iff.mpr ?_")
                    done.append(k + 1)
                    break
                lines[k] = (f"{ind}refine (fun (_ : MeasureTheory.AEStronglyMeasurable {f} {mu}) "
                            f"(h : MeasureTheory.eLpNorm {f} {p} {mu} < ⊤) => MeasureTheory.memLp_iff.mpr h) ?_ ?_")
                done.append(k + 1)
                break
        if done:
            break
    return "\n".join(lines), done


def fix_memlp_ae_side(text, errs):
    """Side goal `AEStronglyMeasurable` left by 4.34 eLpNorm unfolding lemmas in the bound bullet
    after `fix_memlp_refine`: close it with the split-off `hmemlp_ae`."""
    if "hmemlp_ae" not in text:
        return text, []
    lines = text.split("\n")
    done = []
    for err in errs:
        m = re.match(r"^(\d+):(\d+): unsolved goals.*⊢ (?:MeasureTheory\.)?AEStronglyMeasurable", err if isinstance(err, str) else "", re.S)
        if not m:
            continue
        e, c = int(m.group(1)) - 1, int(m.group(2))
        if not (0 <= e < len(lines)) or lines[e][c:c + 1] != "·":
            continue
        j = e
        for q in range(e + 1, len(lines)):
            if not lines[q].strip():
                continue
            if len(lines[q]) - len(lines[q].lstrip()) <= c:
                break
            j = q
        if "all_goals exact hmemlp_ae" in lines[j]:
            continue
        lines.insert(j + 1, " " * (c + 2) + "all_goals exact hmemlp_ae")
        done.append(j + 2)
        break
    return "\n".join(lines), done


SIMP_LEFTOVER = {"0 ≤ Real.pi": "Real.pi_nonneg", "0 ≤ π": "Real.pi_nonneg",
                 "0 < Real.pi": "Real.pi_pos", "0 < π": "Real.pi_pos"}


def simp_leftover(text, errs):
    """4.34 simp no longer closes some side goals (`0 ≤ Real.pi`): add the lemma to that simp call."""
    lines = text.split("\n")
    done = []
    for err in errs:
        m = re.match(r"^(\d+):(\d+): unsolved goals.*⊢ (.+?)\s*$", err if isinstance(err, str) else "", re.S)
        if not m or "⊢" in m.group(3) or m.group(3) not in SIMP_LEFTOVER:
            continue
        i, lem = int(m.group(1)) - 1, SIMP_LEFTOVER[m.group(3)]
        if not 0 <= i < len(lines) or lem in lines[i]:
            continue
        k = re.search(r"\b(simp|simp_all|simpa|field_simp)(?: only)? \[", lines[i])
        if k:
            lines[i] = lines[i][:k.end()] + lem + ", " + lines[i][k.end():]
        else:
            k = re.search(r"\b(simp|simp_all)\b(?! only)(?=\s*(?:at\b|$))", lines[i])
            if not k:
                continue
            lines[i] = lines[i][:k.end()] + f" [{lem}]" + lines[i][k.end():]
        done.append(i + 1)
    return "\n".join(lines), done


NULLMS = re.compile(r"^(\d+):(\d+): Application type mismatch: The argument\s+(.+?)\s+has type\s+(.*?)\s+but is expected to have type\s+(.*?)\s+in the application", re.S)


def fix_null_mset(text, errs):
    """4.34 lemmas such as `eLpNorm_indicator_const` take `NullMeasurableSet s μ`: add `.nullMeasurableSet`."""
    lines = text.split("\n")
    done = []
    for err in errs:
        m = NULLMS.match(err if isinstance(err, str) else "")
        if not m or "MeasurableSet" not in m.group(4) or "NullMeasurableSpace" not in m.group(5) and "NullMeasurableSet" not in m.group(5):
            continue
        i, c, arg = int(m.group(1)) - 1, int(m.group(2)), re.sub(r"\s+", " ", m.group(3))
        if not 0 <= i < len(lines):
            continue
        l, d, p = lines[i], 0, None
        for k in range(c - 1, -1, -1):
            d += (l[k] == ")") - (l[k] == "(")
            if d < 0:
                p = k
                break
        if p is not None and re.match(r"\(\s*(?:MeasureTheory\.)?MeasurableSet\.[\w']+", l[p:]):
            d = 0
            for q in range(p, len(l)):
                d += (l[q] == "(") - (l[q] == ")")
                if d == 0:
                    break
            if d == 0 and not l[q + 1:].startswith(".nullMeasurableSet"):
                lines[i] = l[:q + 1] + ".nullMeasurableSet" + l[q + 1:]
                done.append(i + 1)
        elif re.fullmatch(r"[\w'.]+", arg) and l[c:c + len(arg)] == arg:
            lines[i] = l[:c + len(arg)] + ".nullMeasurableSet" + l[c + len(arg):]
            done.append(i + 1)
    return "\n".join(lines), done


def swap_convert_bullets(text, errs):
    """4.34 `convert` can return its side goals in a different order: make single-line bullets order-tolerant."""
    lines = text.split("\n")
    errl = {int(m.group(1)) - 1 for e in errs for m in [re.match(r"^(\d+):", e if isinstance(e, str) else "")] if m}
    done = []
    for c in range(len(lines)):
        if not re.match(r"\s*convert\b", lines[c]):
            continue
        ind = len(lines[c]) - len(lines[c].lstrip())
        bs = []
        for k in range(c + 1, len(lines)):
            m = re.match(r"(\s*)· (.+)$", lines[k])
            if not m or len(m.group(1)) != ind or "first |" in m.group(2):
                break
            bs.append((k, m.group(2).strip()))
        if len(bs) < 2 or not any(k in errl for k, _ in bs):
            continue
        tacs = [t for _, t in bs]
        for i, (k, t) in enumerate(bs):
            alts = [t] + [u for j, u in enumerate(tacs) if j != i] + ["simp"]
            lines[k] = " " * ind + "· first | " + " | ".join(f"({a})" for a in alts)
            done.append(k + 1)
    return "\n".join(lines), done


def collapse_convert_bullets(text, errs):
    """4.34 `convert` can return fewer side goals than 4.33 did, so the order-tolerant bullets from `swap_convert_bullets` hit
    'No goals'. Replace the run of single-line `· first | ...` bullets with one `all_goals try first | ...` line."""
    lines = text.split("\n")
    errl = {}
    for e in errs:
        m = re.match(r"^(\d+):\d+: (No goals to be solved|unsolved goals)", e if isinstance(e, str) else "")
        if m:
            errl.setdefault(int(m.group(1)) - 1, set()).add(m.group(2))
    if not any("No goals to be solved" in v for v in errl.values()):
        return text, []
    done = []
    for c in range(len(lines) - 1, -1, -1):
        if not re.match(r"\s*convert\b", lines[c]):
            continue
        ind = len(lines[c]) - len(lines[c].lstrip())
        bs = []
        for k in range(c + 1, len(lines)):
            m = re.match(r"(\s*)· first \| (.+)$", lines[k])
            if not m or len(m.group(1)) != ind:
                break
            nxt = lines[k + 1] if k + 1 < len(lines) else ""
            if nxt.strip() and len(nxt) - len(nxt.lstrip()) > ind:
                break
            bs.append((k, m.group(2)))
        if len(bs) < 2 or not any("No goals to be solved" in errl.get(k, ()) for k, _ in bs):
            continue
        alts = []
        for _, b in bs:
            for a in re.findall(r"\(([^()]*(?:\([^()]*\)[^()]*)*)\)", b):
                if a not in alts:
                    alts.append(a)
        lines[bs[0][0]:bs[-1][0] + 1] = [" " * ind + "all_goals try first | " + " | ".join(f"({a}; done)" for a in alts)]
        done.append(bs[0][0] + 1)
    return "\n".join(lines), done


SHADOW = re.compile(r"^(\d+):(\d+): Application type mismatch: The argument\s+((?:[\w']+\.)+([\w']+))\s")


def qualify_shadowed(text, errs):
    """A 4.34 name (e.g. `Std.Total`) now shadows a file-local `Total` opened from its namespace: write the full local name."""
    lines = text.split("\n")
    full, stack = {}, []
    for l in lines:
        m = re.match(r"\s*(namespace|section|end|noncomputable section)\b\s*([\w'.]*)", l)
        if m and m.group(1) == "namespace":
            stack.append(m.group(2))
        elif m and m.group(1) in ("section", "noncomputable section"):
            stack.append("")
        elif m and m.group(1) == "end" and stack:
            stack.pop()
        d = re.match(r"\s*(?:@\[[^\]]*\]\s*)?(?:private |protected |noncomputable )*(?:abbrev|def|theorem|lemma|structure|inductive|instance)\s+([\w']+)\b", l)
        if d:
            ns = ".".join(x for x in stack if x)
            full.setdefault(d.group(1), f"{ns}.{d.group(1)}" if ns else d.group(1))
    done = []
    for e in errs:
        m = SHADOW.match(e if isinstance(e, str) else "")
        if not m:
            continue
        ln, col, printed, tok = int(m.group(1)) - 1, int(m.group(2)), m.group(3), m.group(4)
        q = full.get(tok)
        if not q or q == tok or q == printed or not (0 <= ln < len(lines)):
            continue
        if re.match(re.escape(tok) + r"\b", lines[ln][col:]) and (col == 0 or lines[ln][col - 1] not in ".'_"):
            lines[ln] = lines[ln][:col] + q + lines[ln][col + len(tok):]
            done.append(ln + 1)
    return "\n".join(lines), sorted(set(done))


AMBIG = re.compile(r"^(\d+):(\d+): Ambiguous term\s+(\S+)\s+Possible interpretations:(.*)", re.S)


def qualify_ambiguous(text, errs):
    """4.34 added `_root_.X` (e.g. `map_eq_bot_iff`), clashing with an opened `NS.X`: pick the namespaced one."""
    lines = text.split("\n")
    done = []
    def pos(e):
        m = re.match(r"(\d+):(\d+):", e if isinstance(e, str) else "")
        return (int(m.group(1)), int(m.group(2))) if m else (0, 0)

    for e in sorted(errs, key=pos, reverse=True):
        m = AMBIG.match(e if isinstance(e, str) else "")
        if not m:
            continue
        ln, col, name = int(m.group(1)) - 1, int(m.group(2)), m.group(3)
        names = re.findall(r"^  (@?[^\s:]+)(?:[ \t]*$|[^\n]* :)", m.group(4), re.M)
        roots = [n for n in names if n.startswith("_root_.")]
        other = [n.lstrip("@") for n in names if not n.startswith("_root_.")]
        if len(roots) != 1 or len(other) != 1 or not 0 <= ln < len(lines):
            continue
        if lines[ln][col:col + len(name)] != name or not other[0].endswith("." + name):
            continue
        lines[ln] = lines[ln][:col] + other[0] + lines[ln][col + len(name):]
        done.append(ln + 1)
    return "\n".join(lines), done


def _skip_arg(src, j):
    """End of one applied argument at j (`?_`, `_`, bracketed group, identifier with projections), or None."""
    if src.startswith("?_", j):
        return j + 2
    if j < len(src) and src[j] in "([":
        o, c = src[j], ")]"["([".index(src[j])]
        d = 0
        for k in range(j, len(src)):
            d += src[k] == o
            d -= src[k] == c
            if d == 0:
                p = re.compile(r"(?:\.[\w'!?]+)*").match(src, k + 1)
                return p.end()
        return None
    m = re.compile(r"[\w'!?][\w'!?.]*").match(src, j)
    return m.end() if m and not re.match(r"(?:fun|by|from|with|then|else|at|using)\b", src[j:]) else None


def strip_inferinstance_args(text, errs):
    """4.34: `isProbabilityMeasure_map h` became `inferInstance`; drop the arguments still applied to it."""
    lines = text.split("\n")
    done = []
    for e in sorted((e for e in errs if isinstance(e, str)), key=lambda e: [int(x) for x in e.split(":")[:2] if x.isdigit()], reverse=True):
        m = re.match(r"^(\d+):(\d+): Function expected at\s+inferInstance\b", e)
        if not m:
            continue
        ln, col = int(m.group(1)) - 1, int(m.group(2))
        if not 0 <= ln < len(lines) or not lines[ln].startswith("inferInstance", col):
            continue
        src = "\n".join(lines[ln:])
        j = col + len("inferInstance")
        end = j
        while True:
            k = end
            while k < len(src) and src[k] == " ":
                k += 1
            nxt = _skip_arg(src, k)
            if nxt is None or k == end:
                break
            end = nxt
        if end == j:
            continue
        src = src[:j] + src[end:]
        lines[ln:] = src.split("\n")
        done.append(ln + 1)
    return "\n".join(lines), done


def ipm_map_dot(text, errs):
    """4.34 removed `Measure.isProbabilityMeasure_map` (now an instance): `μ.isProbabilityMeasure_map h` -> `inferInstance`."""
    lines = text.split("\n")
    done = []
    for e in errs:
        m = re.match(r"^(\d+):(\d+): Invalid field `isProbabilityMeasure_map`", e if isinstance(e, str) else "")
        if not m:
            continue
        ln, col = int(m.group(1)) - 1, int(m.group(2))
        if not 0 <= ln < len(lines):
            continue
        recv = re.search(r"[\w'][\w'.]*\.$", lines[ln][:col])
        if not recv or not lines[ln].startswith("isProbabilityMeasure_map ", col):
            continue
        end = _skip_arg(lines[ln], col + len("isProbabilityMeasure_map "))
        if end is None:
            continue
        lines[ln] = lines[ln][:recv.start()] + "inferInstance" + lines[ln][end:]
        done.append(ln + 1)
    return "\n".join(lines), done


def le_tsum_explicit_f(text, errs):
    """4.34 no longer infers `f` in `ENNReal.le_tsum a` against `X ≤ ∑' k, F k`: pass `(f := fun k : T => F k)` read from the expected type."""
    lines = text.split("\n")
    done = []
    for e in errs:
        if not isinstance(e, str):
            continue
        m = re.match(r"^(\d+):(\d+): Type mismatch\s+ENNReal\.le_tsum\b.*?but is expected to have type\s+(.*)$", e, re.S)
        if not m:
            continue
        ln, col = int(m.group(1)) - 1, int(m.group(2))
        exp = " ".join(m.group(3).split("\n\n")[0].split())
        k = exp.find(" ≤ ∑' (")
        if not 0 <= ln < len(lines):
            continue
        if k < 0:
            # the sum is hidden behind a def: abstract the index out of the left-hand side instead
            a = re.match(r"^(\d+):\d+: Type mismatch\s+ENNReal\.le_tsum ([^\W\d][\w']*)\s+has type", e)
            lhs = exp.split(" ≤ ")[0] if exp.count(" ≤ ") == 1 else ""
            if not a or not re.search(r"(?<![\w.'])" + re.escape(a.group(2)) + r"(?![\w'])", lhs):
                continue
            if any(x in lhs for x in ("✝", "?m", "⋯")):
                continue
            line = lines[ln]
            if line.startswith("ENNReal.le_tsum ", col):
                j = col
            elif line.count("ENNReal.le_tsum ") == 1:
                j = line.index("ENNReal.le_tsum ")
            else:
                continue
            lines[ln] = line[:j] + f"ENNReal.le_tsum (f := fun {a.group(2)} => {lhs}) " + line[j + len("ENNReal.le_tsum "):]
            done.append(ln + 1)
            continue
        rhs = exp[k + len(" ≤ ∑' "):]
        d, end = 0, None
        for i, ch in enumerate(rhs):
            d += ch == "("
            d -= ch == ")"
            if d == 0:
                end = i
                break
        if end is None:
            continue
        name, sep, ty = rhs[1:end].partition(" : ")
        rest = rhs[end + 1:]
        if not sep or not re.fullmatch(r"[^\W\d][\w'₀-₉]*", name):
            continue
        if rest.startswith(", "):
            body = rest[2:]
        elif rest.startswith(" ("):
            body = "∑' " + rest[1:]
        else:
            continue
        if any(x in body + ty for x in ("✝", "?m", "⋯")):
            continue
        line = lines[ln]
        if line.startswith("ENNReal.le_tsum ", col):
            j = col
        elif line.count("ENNReal.le_tsum ") == 1:
            j = line.index("ENNReal.le_tsum ")
        else:
            continue
        lines[ln] = line[:j] + f"ENNReal.le_tsum (f := fun {name} : {ty} => {body}) " + line[j + len("ENNReal.le_tsum "):]
        done.append(ln + 1)
    return "\n".join(lines), done


def psd_zero_iff_named(text, errs):
    """4.34 made `x` implicit in `PosSemidef.dotProduct_mulVec_zero_iff`: `h.dotProduct_mulVec_zero_iff v` -> `(x := v)`."""
    lines = text.split("\n")
    done = []
    for e in errs:
        if not isinstance(e, str):
            continue
        m = re.match(r"^(\d+):(\d+): Function expected at\s+\S*dotProduct_mulVec_zero_iff\b.*?applied to the argument\s+(.+?)\s*$", e, re.S)
        if not m or "\n" in m.group(3).strip():
            continue
        ln, arg = int(m.group(1)) - 1, m.group(3).strip()
        if not 0 <= ln < len(lines):
            continue
        line = lines[ln]
        k = line.find("dotProduct_mulVec_zero_iff", int(m.group(2)))
        if k < 0:
            continue
        j = line.find(" " + arg, k)
        if j < 0 or line[j + 1 + len(arg):j + 2 + len(arg)] not in ("", ")", " ", ","):
            continue
        lines[ln] = line[:j + 1] + f"(x := {arg})" + line[j + 1 + len(arg):]
        done.append(ln + 1)
    return "\n".join(lines), done


def ideal_under_def(text, errs):
    """4.34 `Ideal.under` no longer unfolds to `Ideal.comap (algebraMap ..)` for `rw`: insert `(←) Ideal.under_def` before the failing rewrite."""
    lines = text.split("\n")
    done = []
    for e in sorted((x for x in errs if isinstance(x, str)), key=lambda x: [int(v) for v in re.findall(r"^(\d+):(\d+)", x)[0]] if re.match(r"^\d+:\d+", x) else [0, 0], reverse=True):
        m = re.match(r"^(\d+):(\d+): Tactic `rewrite` failed: Did not find an occurrence of the pattern\s+(.*?)\s+in the target expression\s+(.*)$", e, re.S)
        if not m:
            continue
        pat, tgt = m.group(3), m.group(4).split("\n\n")[0]
        if re.match(r"Ideal\.comap \(algebraMap ", pat) and "Ideal.under " in tgt:
            ins = "Ideal.under_def, "
        elif re.match(r"Ideal\.under ", pat) and "Ideal.comap (algebraMap " in tgt:
            ins = "← Ideal.under_def, "
        else:
            continue
        ln, col = int(m.group(1)) - 1, int(m.group(2))
        if not 0 <= ln < len(lines):
            continue
        line = lines[ln]
        if col > len(line) or not re.search(r"\b(?:rw|rwa|erw|rewrite|simp only|nth_rw \d+)\s*\[[^\]]*$", line[:col]):
            continue
        lines[ln] = line[:col] + ins + line[col:]
        done.append(ln + 1)
    return "\n".join(lines), done


def _match_close(line, i, op="(", cl=")"):
    d = 0
    for k in range(i, len(line)):
        d += line[k] == op
        d -= line[k] == cl
        if d == 0:
            return k
    return None


def memlp_lt_top(text, errs):
    """4.34 `MemLp f p μ` is `eLpNorm f p μ < ⊤`: `h.1` -> `h.aestronglyMeasurable`, `h.2` -> `h.eLpNorm_lt_top`, `⟨hm, hlt⟩` -> `hlt`."""
    lines = text.split("\n")
    done = []
    keyed = []
    for e in errs:
        m = isinstance(e, str) and re.match(r"^(\d+):(\d+): ", e)
        if m and "WithTop.LT" in e:
            keyed.append((int(m.group(1)) - 1, int(m.group(2)), e))
    for ln, col, e in sorted(keyed, reverse=True):
        if not 0 <= ln < len(lines) or col >= len(lines[ln]):
            continue
        line = lines[ln]
        if "Invalid projection" in e:
            if line[col] == "(":
                end = _match_close(line, col)
                if end is None:
                    continue
                end += 1
            else:
                mm = re.match(r"[^\W\d][\w'₀-₉]*(?:\.[^\W\d][\w'₀-₉]*)*", line[col:])
                if not mm:
                    continue
                end = col + mm.end()
            for _ in range(_proj_depth(e)):
                q = re.match(r"\.[12](?![\w'])", line[end:])
                if not q:
                    break
                end += q.end()
            pm = re.match(r"\.([12])(?![\w'])", line[end:])
            if not pm:
                continue
            new = ".aestronglyMeasurable" if pm.group(1) == "1" else ".eLpNorm_lt_top"
            lines[ln] = line[:end] + new + line[end + 2:]
            done.append(ln + 1)
        elif "Invalid `⟨...⟩` notation" in e and line[col] == "⟨":
            end = _match_close(line, col, "⟨", "⟩")
            if end is None:
                continue
            inner = line[col + 1:end]
            parts, d, cur = [], 0, ""
            for ch in inner:
                d += ch in "([{⟨"
                d -= ch in ")]}⟩"
                if ch == "," and d == 0:
                    parts.append(cur)
                    cur = ""
                else:
                    cur += ch
            parts.append(cur)
            if len(parts) != 2 or not parts[1].strip():
                continue
            b = parts[1].strip()
            if b == "?_" or b.startswith("by"):
                b = "(MeasureTheory.memLp_iff.mpr " + (b if b == "?_" else "(" + b + ")") + ")"
            elif not re.fullmatch(r"[\w'.?₀-₉]+", b):
                b = "(" + b + ")"
            lines[ln] = line[:col] + b + line[end + 1:]
            done.append(ln + 1)
    return "\n".join(lines), done


def _take_arg(line, i):
    """End index of the term starting at `line[i]` (identifier/`_`/bracketed, with `⇑` prefix and projections), or None."""
    j = i
    if line.startswith("⇑", j):
        j += 1
    if j < len(line) and line[j] in "([⟨":
        cl = {"(": ")", "[": "]", "⟨": "⟩"}[line[j]]
        k = _match_close(line, j, line[j], cl)
        if k is None:
            return None
        j = k + 1
    else:
        m = re.match(r"[^\W\d][\w'₀-₉]*(?:\.[^\W\d][\w'₀-₉]*)*|_(?![\w'])", line[j:])
        if not m:
            return None
        j += m.end()
    while True:
        m = re.match(r"\.[^\W\d][\w'₀-₉]*", line[j:])
        if not m:
            return j
        j += m.end()


def map_smul_named(text, errs):
    """4.34 `Measure.map_smul (c) {μ} {f} (hf : AEMeasurable f μ)`: `map_smul c μ f` -> `map_smul c (μ := μ) (f := f) (by fun_prop)`."""
    lines = text.split("\n")
    done = []
    for ln in sorted({int(m.group(1)) - 1 for e in errs if isinstance(e, str)
                      for m in [re.match(r"^(\d+):\d+: (?:Function expected at\s+(?:MeasureTheory\.)?(?:Measure\.)?map_smul\b|Application type mismatch: The argument.*?but is expected to have type\s+AEMeasurable\b.*?in the application\s+(?:MeasureTheory\.)?Measure\.map_smul\b)", e, re.S)] if m}, reverse=True):
        if not 0 <= ln < len(lines):
            continue
        line, out, pos, hit = lines[ln], "", 0, False
        for m in re.finditer(r"(?<![\w.'])(?:MeasureTheory\.)?Measure\.map_smul(?![\w'])((?:\s*\([A-Za-z]+ := [^()]*\))*)", line):
            j, args = m.end(), []
            for _ in range(3):
                if not line.startswith(" ", j):
                    break
                k = _take_arg(line, j + 1)
                if k is None:
                    break
                args.append(line[j + 1:k])
                j = k
            if len(args) != 3 or (j < len(line) and line[j] not in " ,])"):
                continue
            c, mu, f = args
            new = line[m.start():m.end()] + " " + c
            if mu != "_":
                new += f" (μ := {mu})"
            if f != "_":
                new += f" (f := {f})"
            new += " (by fun_prop)"
            out += line[pos:m.start()] + new
            pos, hit = j, True
        if hit:
            lines[ln] = out + line[pos:]
            done.append(ln + 1)
    return "\n".join(lines), done


def isintegral_drop_inj(text, errs):
    """4.34 `isIntegral_algebraMap_iff` takes `[FaithfulSMul A B]` instead of an explicit injectivity proof: drop that argument."""
    lines = text.split("\n")
    done = []
    for ln in sorted({int(m.group(1)) - 1 for e in errs if isinstance(e, str)
                      for m in [re.match(r"^(\d+):\d+: Function expected at\s+isIntegral_algebraMap_iff\b", e)] if m}, reverse=True):
        if not 0 <= ln < len(lines):
            continue
        line, out, pos, hit = lines[ln], "", 0, False
        for m in re.finditer(r"(?<![\w.'])isIntegral_algebraMap_iff(?![\w'])((?:\s*\([A-Za-z]+ := [^()]*\))*)", line):
            j = m.end()
            if not line.startswith(" ", j):
                continue
            k = _take_arg(line, j + 1)
            if k is None or (k < len(line) and line[k] not in " ,])"):
                continue
            out += line[pos:m.end()]
            pos, hit = k, True
        if hit:
            lines[ln] = out + line[pos:]
            done.append(ln + 1)
    return "\n".join(lines), done


def haslaw_wrap(text, errs):
    """4.34 lemmas take `HasLaw X μ P` where 4.33 took `Measure.map X P = μ`: pass `{ map_eq := h }` (aemeasurable is an autoParam)."""
    lines = text.split("\n")
    done = []
    keyed = []
    for e in errs:
        m = isinstance(e, str) and re.match(r"^(\d+):(\d+): Application type mismatch: The argument\s+(.+?)\s+has type\s+(?:MeasureTheory\.)?Measure\.map .*?but is expected to have type\s+(?:ProbabilityTheory\.)?HasLaw\b", e, re.S)
        if m and "\n" not in m.group(3).strip():
            keyed.append((int(m.group(1)) - 1, int(m.group(2)), m.group(3).strip()))
    for ln, col, arg in sorted(keyed, reverse=True):
        if not 0 <= ln < len(lines):
            continue
        line = lines[ln]
        if line.startswith(arg, col):
            j = col
        elif line.startswith("(" + arg + ")", col):
            j, arg = col, "(" + arg + ")"
        else:
            continue
        lines[ln] = line[:j] + "{ map_eq := " + arg + " }" + line[j + len(arg):]
        done.append(ln + 1)
    return "\n".join(lines), done


def multiplicity_mpr(text, errs):
    """4.34: `multiplicity_eq_zero` now needs `FiniteMultiplicity`; `multiplicity_eq_zero.mpr h` -> `multiplicity_eq_zero_of_not_dvd h`."""
    lines = text.split("\n")
    done = []
    for ln in _errlines(errs, r"(?:Unknown constant `multiplicity_eq_zero\.mpr`|Invalid projection: Projections cannot be used on functions, and\s+multiplicity_eq_zero\b)"):
        if 0 <= ln < len(lines) and re.search(r"(?<![\w.])multiplicity_eq_zero\.(?:mpr|2)\b", lines[ln]):
            lines[ln] = re.sub(r"(?<![\w.])multiplicity_eq_zero\.(?:mpr|2)\b", "multiplicity_eq_zero_of_not_dvd", lines[ln])
            done.append(ln + 1)
    return "\n".join(lines), done



ALT_NAME = re.compile(r"^(\d+):(\d+): Invalid alternative name `([^`]+)`: Expected `([^`]+)`")

def fix_alt_name(text, errs):
    """4.34 renamed constructor cases (e.g. `C1` -> `one`); rename the `| C1 =>` alternative the compiler rejects."""
    lines = text.split("\n")
    done = []
    for e in errs:
        m = ALT_NAME.match(e if isinstance(e, str) else "")
        if not m:
            continue
        ln, col, old, new = int(m.group(1)) - 1, int(m.group(2)), m.group(3), m.group(4)
        if not re.fullmatch(r"[\w'.]+", new) or not 0 <= ln < len(lines):
            continue
        i = lines[ln].find(old, col)
        if i < 0 or not re.match(r"\|\s*$", lines[ln][:i].rstrip()[-1:] + " ") and "|" not in lines[ln][:i]:
            continue
        lines[ln] = lines[ln][:i] + new + lines[ln][i + len(old):]
        done.append(ln + 1)
    return "\n".join(lines), done


UNK_HIDING = re.compile(r"^(\d+):(\d+): Unknown constant `([^`]+)`")

def drop_unknown_hiding(text, errs):
    """`open NS hiding x` fails once the corpus no longer defines `NS.x` (e.g. Mathlib now provides it); drop `x` from the hiding list."""
    lines = text.split("\n")
    done = []
    for e in errs:
        m = UNK_HIDING.match(e if isinstance(e, str) else "")
        if not m:
            continue
        ln, full = int(m.group(1)) - 1, m.group(3)
        if not 0 <= ln < len(lines):
            continue
        h = re.match(r"^(\s*open\s+(?:scoped\s+)?)([\w.'«»]+)(\s+hiding\s+)(.*)$", lines[ln])
        if not h or not full.startswith(h.group(2) + "."):
            continue
        short = full[len(h.group(2)) + 1:]
        names = h.group(4).split()
        if short not in names:
            continue
        rest = [n for n in names if n != short]
        lines[ln] = h.group(1) + h.group(2) + (h.group(3) + " ".join(rest) if rest else "")
        done.append(ln + 1)
    return "\n".join(lines), done


ROOT_MOVED = {"_root_.not_imp": "Classical.not_imp"}


def fix_root_moved(text, errs):
    """4.34 moved some root lemmas into a namespace (`not_imp` is now `Classical.not_imp`); requalify `_root_.x` the compiler rejects."""
    lines = text.split("\n")
    done = []
    for e in errs:
        m = UNKID.match(e if isinstance(e, str) else "")
        if not m:
            continue
        ln, name = int(m.group(1)) - 1, m.group(3)
        old = next((k for k in ROOT_MOVED if name == k or name.startswith(k + ".")), None)
        if old is None or not 0 <= ln < len(lines):
            continue
        new = re.sub(r"(?<![\w'.])" + re.escape(old) + r"(?![\w'])", ROOT_MOVED[old], lines[ln])
        if new != lines[ln]:
            lines[ln] = new
            done.append(ln + 1)
    return "\n".join(lines), done


MAP_HF_LEMMAS = re.compile(r"(?<![\w'])(?:Measure\.)?map_(?:smul|add|sum|finset_sum'?)(?![\w'])")


def close_map_hf(text, errs):
    """4.34 `Measure.map_smul`/`map_add`/`map_sum` take `hf : AEMeasurable f μ`; `rw` leaves it as goal `case hf`. Close it with `fun_prop` right after the rewrite."""
    if not any(isinstance(e, str) and "case hf" in e and "AEMeasurable" in e for e in errs):
        return text, []
    lines = text.split("\n")
    done = []
    k = 0
    while k < len(lines):
        m = re.search(r"\b(?:rw|rwa|erw|nth_rw\s+\d+)\s*\[", lines[k])
        if not m:
            k += 1
            continue
        depth, end, body = 0, None, ""
        for j in range(k, min(k + 12, len(lines))):
            for c in (lines[j][m.end() - 1:] if j == k else lines[j]):
                body += c
                depth += (c == "[") - (c == "]")
                if depth == 0:
                    break
            if depth == 0:
                end = j
                break
        if end is None:
            k += 1
            continue
        tail = lines[end][lines[end].rindex("]") + 1:]
        if re.fullmatch(r"(\s+at\s+[\w'⊢ ]+)?\s*", tail) and "<;>" not in lines[end] and MAP_HF_LEMMAS.search(body):
            lines[end] = lines[end].rstrip() + " <;> try fun_prop"
            done.append(end + 1)
        k = end + 1
    return "\n".join(lines), done


ELM_HOM = re.compile(r"^(\d+):(\d+): Invalid field `(val|property)`: The environment does not contain `CategoryTheory\.Functor\.Elements\.Hom\.\3`")
ELM_NEW = {"val": "hom", "property": "map_val"}


def elements_hom_field(text, errs):
    """4.34 made `Functor.Elements` morphisms a structure (`hom`, `map_val`) instead of a subtype: `f.val` -> `f.hom`, `f.property` -> `f.map_val`."""
    lines = text.split("\n")
    hits = []
    for e in errs:
        m = ELM_HOM.match(e if isinstance(e, str) else "")
        if m:
            hits.append((int(m.group(1)) - 1, int(m.group(2)), m.group(3)))
    done = []
    for i, c, f in sorted(set(hits), key=lambda h: (h[0], -h[1])):
        if not 0 <= i < len(lines):
            continue
        mm = re.compile(r"\." + f + r"(?![\w'])").search(lines[i], c)
        if mm:
            lines[i] = lines[i][:mm.start()] + "." + ELM_NEW[f] + lines[i][mm.end():]
            done.append(i + 1)
    return ("\n".join(lines), done) if done else (text, [])


DROPPED_ARG = re.compile(r"^(\d+):(\d+): Application type mismatch: The argument\s+(.+?)\s+has type.*?but is expected to have type\s+MemLp .*?in the application\s+.*?\bMemLp\.induction_dense\b", re.S)


def drop_induction_dense_h2p(text, errs):
    """4.34 `MemLp.induction_dense` dropped `h2P : ∀ f, P f → AEStronglyMeasurable f μ`; delete the argument Lean rejects in `hf`'s slot."""
    lines = text.split("\n")
    hits = []
    for e in errs:
        m = DROPPED_ARG.match(e if isinstance(e, str) else "")
        if m:
            hits.append((int(m.group(1)) - 1, int(m.group(2))))
    done = []
    for i, c in sorted(set(hits), reverse=True):
        if not 0 <= i < len(lines):
            continue
        l = lines[i]
        if l[c:c + 1] == "(":
            d = 0
            for j in range(c, len(l)):
                d += (l[j] == "(") - (l[j] == ")")
                if d == 0:
                    break
            if d:
                continue
            j += 1
        else:
            t = re.match(r"[^\s()]+", l[c:])
            if not t:
                continue
            j = c + t.end()
        lines[i] = l[:c] + l[j:].lstrip(" ") if l[j:].strip() else l[:c].rstrip()
        done.append(i + 1)
    return ("\n".join(lines), done) if done else (text, [])


TFAE_IDX = re.compile(r"^(\d+):(\d+): (?:TFAE indices start at 1|could not synthesize default value for parameter '[^']*Mathlib\.Data\.List\.TFAE|Tactic `rfl` failed: The left-hand side\s+\[.*\]\[[^\[\]]*- 1\]\?\s+is not definitionally equal)", re.S)
TFAE_ARG = r"(\d+|\(\s*\d+\s*-\s*\d+\s*\))"


def tfae_out_one_based(text, errs):
    """4.34 `TFAE.out i j` is 1-based (4.33 was 0-based): shift both indices of the `.out` call Lean rejects."""
    lines = text.split("\n")
    locs = set()
    for e in errs:
        m = TFAE_IDX.match(e if isinstance(e, str) else "")
        if m:
            locs.add((int(m.group(1)) - 1, int(m.group(2))))

    def bump(a):
        a = a.strip("() ")
        if "-" in a:
            x, y = (int(t) for t in a.split("-"))
            return str(x - y + 1)
        return str(int(a) + 1)

    done = []
    pat = re.compile(r"(\.out|TFAE\.out\s+\S+)(\s+)" + TFAE_ARG + r"(\s+)" + TFAE_ARG + r"(?![\w'])")
    for i, c in sorted(locs, reverse=True):
        for k in range(i, min(i + 3, len(lines))):
            m = pat.search(lines[k], c if k == i else 0)
            if m:
                lines[k] = lines[k][:m.start()] + m.group(1) + m.group(2) + bump(m.group(3)) + m.group(4) + bump(m.group(5)) + lines[k][m.end():]
                done.append(k + 1)
                break
    return ("\n".join(lines), sorted(set(done))) if done else (text, [])


WF_WHERE = re.compile(r"^(\d+):(\d+): invalid \{\.\.\.\} notation, structure type expected\s+WellFounded\b")


def wf_where_to_term(text, errs):
    """4.34 made `WellFoundedLT`/`WellFoundedGT` unfold to `WellFounded`, so `instance : WellFoundedLT X where wf := p` -> `instance : WellFoundedLT X := p`."""
    lines = text.split("\n")
    rows = {int(m.group(1)) - 1 for e in errs if (m := WF_WHERE.match(e if isinstance(e, str) else ""))}
    done = []
    for i in sorted(rows, reverse=True):
        if not 0 <= i < len(lines) or not re.search(r"\bWellFounded(?:LT|GT)\b.*\bwhere\s*$", lines[i]):
            continue
        j = i + 1
        while j < len(lines) and not lines[j].strip():
            j += 1
        m = re.match(r"^(\s+)wf\s*:=\s?(.*)$", lines[j]) if j < len(lines) else None
        if not m:
            continue
        ind = len(m.group(1))
        k = j + 1
        while k < len(lines) and (not lines[k].strip() or len(lines[k]) - len(lines[k].lstrip(" ")) > ind):
            k += 1
        if k < len(lines) and len(lines[k]) - len(lines[k].lstrip(" ")) == ind and re.match(r"\s*[\w']+\s*(?:[\w'(]|:=)", lines[k]):
            continue
        lines[i] = re.sub(r"\bwhere\s*$", ":=", lines[i])
        lines[j] = m.group(1) + m.group(2)
        done.append(i + 1)
    return ("\n".join(lines), sorted(done)) if done else (text, [])


CLE_LIP = re.compile(r"^(\d+):(\d+): Invalid field notation: Function `ContinuousLinearEquiv\.lipschitz` does not have a usable parameter")


WF_FIELD = re.compile(r"^(\d+):(\d+): Invalid field `wf`: The environment does not contain `WellFounded\.wf`")


WF_ANON = re.compile(
    r"^(\d+):(\d+): (?:Invalid `⟨\.\.\.⟩` notation: The expected type\s+∀ \(\w+ : .*?\), Acc\b"
    r"|Application type mismatch: The argument.*?has type\s+WellFounded\b.*?but is expected to have type\s+∀ \(\w+ : .*?\), Acc\b)",
    re.S,
)


def wf_anon_unwrap(text, errs):
    """4.34 `WellFoundedLT/GT α` unfolds to `WellFounded`, so `⟨h⟩` now builds `WellFounded.intro h`: drop that `⟨⟩`."""
    lines = text.split("\n")
    done = []
    locs = {(int(m.group(1)) - 1, int(m.group(2))) for e in errs if (m := WF_ANON.match(e if isinstance(e, str) else ""))}
    for i, c in sorted(locs, reverse=True):
        if not 0 <= i < len(lines) or c > len(lines[i]):
            continue
        l = lines[i]
        j = c - 1
        while j >= 0 and l[j] == " ":
            j -= 1
        if j >= 0 and l[j] == "⟨":
            end = _match_close(l, j, "⟨", "⟩")
            if end is None:
                continue
            lines[i] = l[:j] + l[j + 1:end] + l[end + 1:]
            done.append(i + 1)
        elif l[:c].rstrip().endswith("WellFounded.intro"):
            k = l[:c].rstrip().rfind("WellFounded.intro")
            lines[i] = l[:k] + l[c:]
            done.append(i + 1)
    return ("\n".join(lines), sorted(done)) if done else (text, [])


PAIRWISE_COMM_ERR = re.compile(r"^(\d+):\d+: .*?≠[^\n]*→\s+Commute\b", re.S)
PAIRWISE_COMM_LEMMA = re.compile(r"\b(?:isMulCommutative_closure|isMulCommutative_adjoin|closureComm\w*OfComm|adjoinComm\w*OfComm)\b")


def _top_patterns(s):
    n, depth, tok = 0, 0, False
    for ch in s:
        if ch in "(⟨[{":
            depth += 1
        elif ch in ")⟩]}":
            depth -= 1
        if depth == 0 and ch == " ":
            tok = False
        elif not tok:
            n, tok = n + 1, True
    return n


FORGET2_COMM_ERR = re.compile(r"failed to synthesize instance of type class\s+Comm(?:Semir|R)ing ↑\(\([^()]+ ⋙ forget₂ CommRingCat RingCat\)\.obj")


def commring_forget2_inst(text, errs):
    """4.34 no longer finds `CommRing ↑((R ⋙ forget₂ CommRingCat RingCat).obj X)`: add a file-local instance via `R.obj X` after the imports."""
    if "instCommRingForget₂ObjMig" in text or not any(isinstance(e, str) and FORGET2_COMM_ERR.search(e) for e in errs):
        return text, []
    lines = text.split("\n")
    k = max((i for i, x in enumerate(lines) if re.match(r"^(?:public |meta |private )*import\s", x)), default=None)
    if k is None:
        return text, []
    lines[k + 1:k + 1] = ["", "universe uMig vMig in",
                          f"instance instCommRingForget₂ObjMig{hashlib.md5(text.encode()).hexdigest()[:8]} {{C : Type uMig}} [CategoryTheory.Category.{{vMig}} C]",
                          "    (R : CategoryTheory.Functor C CommRingCat) (X : C) :",
                          "    CommRing ((CategoryTheory.Functor.comp R (CategoryTheory.forget₂ CommRingCat RingCat)).obj X) :=",
                          "  inferInstanceAs (CommRing (R.obj X))"]
    return "\n".join(lines), [k + 2]


def pairwise_commute_intro(text, errs):
    """4.34 closure/adjoin commutativity lemmas take `s.Pairwise Commute`: the old 4-binder `intro` gets a `_` for `x ≠ y`, then `show _ * _ = _ * _`."""
    lines = text.split("\n")
    done = set()
    for ln in sorted({int(m.group(1)) - 1 for e in errs if isinstance(e, str) and (m := PAIRWISE_COMM_ERR.match(e))}, reverse=True):
        k = next((k for k in range(min(ln, len(lines) - 1), max(-1, ln - 40), -1) if PAIRWISE_COMM_LEMMA.search(lines[k])), None)
        if k is None:
            continue
        j = next((j for j in range(k, min(k + 4, len(lines))) if re.match(r"^\s*r?intro\s+[^;]*$", lines[j])), None)
        if j is None or j in done:
            continue
        m = re.match(r"^(\s*)(r?intro)\s+(.*?)\s*$", lines[j])
        if _top_patterns(m.group(3)) != 4:
            continue
        lines[j] = f"{m.group(1)}{m.group(2)} {m.group(3)} _"
        if not (j + 1 < len(lines) and lines[j + 1].lstrip().startswith("show ")):
            lines.insert(j + 1, f"{m.group(1)}show _ * _ = _ * _")
        done.add(j)
    return ("\n".join(lines), sorted(d + 1 for d in done)) if done else (text, [])


def coeff_zero_apply(text, errs):
    """4.34 `MvPolynomial.coeff_zero : (0 : MvPolynomial σ R).coeff = 0`: an applied `MvPolynomial.coeff_zero m` becomes `(by rw [MvPolynomial.coeff_zero]; try rfl)`."""
    lines = text.split("\n")
    done = []
    for ln in sorted({int(m.group(1)) - 1 for e in errs if isinstance(e, str)
                      for m in [re.match(r"^(\d+):\d+: Function expected at\s+(?:MvPolynomial\.)?coeff_zero\b", e)] if m}, reverse=True):
        if not 0 <= ln < len(lines):
            continue
        l, out, pos = lines[ln], "", 0
        for m in re.finditer(r"(?<![\w.'])((?:MvPolynomial\.)?coeff_zero)(?![\w'.]) ", l):
            k = _take_arg(l, m.end())
            if k is None:
                continue
            out += l[pos:m.start()] + "(by rw [MvPolynomial.coeff_zero]; try rfl)"
            pos = k
        if pos:
            lines[ln] = out + l[pos:]
            done.append(ln + 1)
    return ("\n".join(lines), sorted(done)) if done else (text, [])


def wf_field_drop(text, errs):
    """4.34 made `WellFoundedLT`/`WellFoundedGT` unfold to `WellFounded`, so `h.wf` -> `h`."""
    lines = text.split("\n")
    locs = {(int(m.group(1)) - 1, int(m.group(2))) for e in errs if (m := WF_FIELD.match(e if isinstance(e, str) else ""))}
    done = []
    for i, c in sorted(locs, reverse=True):
        if not 0 <= i < len(lines):
            continue
        pat = re.compile(r"\.wf(?![\w'])")
        m = pat.search(lines[i], max(0, c - 1)) or pat.search(lines[i])
        if m:
            lines[i] = lines[i][:m.start()] + lines[i][m.end():]
            done.append(i + 1)
    return ("\n".join(lines), sorted(set(done))) if done else (text, [])


def cle_lipschitz_with(text, errs):
    """4.34 made `ContinuousLinearEquiv.lipschitz` a deprecated alias that dot notation can't use: `e.lipschitz` -> `e.lipschitzWith`."""
    lines = text.split("\n")
    locs = {(int(m.group(1)) - 1, int(m.group(2))) for e in errs if (m := CLE_LIP.match(e if isinstance(e, str) else ""))}
    done = []
    for i, c in sorted(locs, reverse=True):
        if not 0 <= i < len(lines):
            continue
        m = re.compile(r"\.lipschitz(?![\w'])").search(lines[i], c)
        if m:
            lines[i] = lines[i][:m.start()] + ".lipschitzWith" + lines[i][m.end():]
            done.append(i + 1)
    return ("\n".join(lines), sorted(set(done))) if done else (text, [])


FIXERS = [
    ("shim_nhds_compact", lambda t, e, i: shim_nhds_compact(t, e)),
    ("drop_no_goals", lambda t, e, i: drop_no_goals(t, e)),
    ("drop_dup_decls", drop_dup_decls),
    ("drop_bad_alts", lambda t, e, i: drop_bad_alts(t, e)),
    ("fix_map_aemeasurable", lambda t, e, i: fix_map_aemeasurable(t, e)),
    ("drop_pmap_proof", lambda t, e, i: drop_pmap_proof(t, e)),
    ("pmap_proof_to_fun", lambda t, e, i: pmap_proof_to_fun(t, e)),
    ("wf_of_wellorder", lambda t, e, i: wf_of_wellorder(t, e)),
    ("ipm_unfold", lambda t, e, i: ipm_unfold(t, e)),
    ("fix_pairwise_commute", lambda t, e, i: fix_pairwise_commute(t, e)),
    ("fix_ne_commute", lambda t, e, i: fix_ne_commute(t, e)),
    ("simp_leftover", lambda t, e, i: simp_leftover(t, e)),
    ("drop_bad_named_args", lambda t, e, i: drop_bad_named_args(t, e)),
    ("bump_heartbeats", lambda t, e, i: bump_heartbeats(t, e)),
    ("requalify_unknown", requalify_unknown),
    ("qualify_ambiguous", lambda t, e, i: qualify_ambiguous(t, e)),
    ("qualify_shadowed", lambda t, e, i: qualify_shadowed(t, e)),
    ("simp_coeff_add", lambda t, e, i: simp_coeff_add(t, e)),
    ("disch_aesm", lambda t, e, i: disch_aesm(t, e)),
    ("supply_aesm_have", lambda t, e, i: supply_aesm_have(t, e)),
    ("fix_null_mset", lambda t, e, i: fix_null_mset(t, e)),
    ("dsimp_cond", lambda t, e, i: dsimp_cond(t, e)),
    ("rw_pi_add_apply", lambda t, e, i: rw_pi_add_apply(t, e)),
    ("ideal_dot", lambda t, e, i: ideal_dot(t, e)),
    ("elements_hom_field", lambda t, e, i: elements_hom_field(t, e)),
    ("drop_induction_dense_h2p", lambda t, e, i: drop_induction_dense_h2p(t, e)),
    ("tfae_out_one_based", lambda t, e, i: tfae_out_one_based(t, e)),
    ("cle_lipschitz_with", lambda t, e, i: cle_lipschitz_with(t, e)),
    ("wf_where_to_term", lambda t, e, i: wf_where_to_term(t, e)),
    ("wf_field_drop", lambda t, e, i: wf_field_drop(t, e)),
    ("natcast_le_one_args", lambda t, e, i: natcast_le_one_args(t, e)),
    ("simp_coeff_ident", lambda t, e, i: simp_coeff_ident(t, e)),
    ("drop_unknown_option", lambda t, e, i: drop_unknown_option(t, e)),
    ("drop_omit", lambda t, e, i: drop_omit(t, e)),
    ("memlp_mul_dot", lambda t, e, i: memlp_mul_dot(t, e)),
    ("strip_inferinstance_args", lambda t, e, i: strip_inferinstance_args(t, e)),
    ("ipm_map_dot", lambda t, e, i: ipm_map_dot(t, e)),
    ("multiplicity_mpr", lambda t, e, i: multiplicity_mpr(t, e)),
    ("le_tsum_explicit_f", lambda t, e, i: le_tsum_explicit_f(t, e)),
    ("psd_zero_iff_named", lambda t, e, i: psd_zero_iff_named(t, e)),
    ("ideal_under_def", lambda t, e, i: ideal_under_def(t, e)),
    ("memlp_lt_top", lambda t, e, i: memlp_lt_top(t, e)),
    ("map_smul_named", lambda t, e, i: map_smul_named(t, e)),
    ("haslaw_wrap", lambda t, e, i: haslaw_wrap(t, e)),
    ("isintegral_drop_inj", lambda t, e, i: isintegral_drop_inj(t, e)),
    ("unname_end", lambda t, e, i: unname_end(t, e)),
    ("open_complex_order", lambda t, e, i: open_complex_order(t, e)),
    ("fix_alt_name", lambda t, e, i: fix_alt_name(t, e)),
    ("drop_unknown_hiding", lambda t, e, i: drop_unknown_hiding(t, e)),
    ("fix_root_moved", lambda t, e, i: fix_root_moved(t, e)),
    ("close_map_hf", lambda t, e, i: close_map_hf(t, e)),
    ("fix_memlp_proj", lambda t, e, i: fix_memlp_proj(t, e)),
    ("fix_memlp_refine", lambda t, e, i: fix_memlp_refine(t, e)),
    ("fix_memlp_ae_side", lambda t, e, i: fix_memlp_ae_side(t, e)),
    ("fix_memlp_anon", lambda t, e, i: fix_memlp_anon(t, e)),
    ("fix_hgl_anon", lambda t, e, i: fix_hgl_anon(t, e)),
    ("fix_cde_x", lambda t, e, i: fix_cde_x(t, e)),
    ("drop_noop_inst", lambda t, e, i: drop_noop_inst(t, e)),
    ("simp_mv_coeff_zero", lambda t, e, i: simp_mv_coeff_zero(t, e)),
    ("rw_mv_coeff_pointwise", lambda t, e, i: rw_mv_coeff_pointwise(t, e)),
    ("fix_ediam_set", lambda t, e, i: fix_ediam_set(t, e)),
    ("rw_to_erw", lambda t, e, i: rw_to_erw(t, e)),
    ("swap_convert_bullets", lambda t, e, i: swap_convert_bullets(t, e)),
    ("collapse_convert_bullets", lambda t, e, i: collapse_convert_bullets(t, e)),
    ("wf_anon_unwrap", lambda t, e, i: wf_anon_unwrap(t, e)),
    ("coeff_zero_apply", lambda t, e, i: coeff_zero_apply(t, e)),
    ("pairwise_commute_intro", lambda t, e, i: pairwise_commute_intro(t, e)),
    ("commring_forget2_inst", lambda t, e, i: commring_forget2_inst(t, e)),
]


def fixers_for_pair(versions, idx):
    return FIXERS if tuple(versions) == ("v4.33.1", "v4.34.0") and idx else ()
