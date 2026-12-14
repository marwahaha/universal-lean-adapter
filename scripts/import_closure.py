#!/usr/bin/env python3
"""Restore a file's v4.33.1 import closure on v4.34.0.

Mathlib 4.34 trimmed many transitive imports, so a corpus file can lose constants and instances it
used to get indirectly ("Unknown constant", "failed to synthesize"). We add imports for the
modules that were in the file's old closure, still exist, and are no longer reached.
  scripts/import_closure.py graph WS OUT.json          module -> imports, from WS/.lake/packages/*
  scripts/import_closure.py fix OLD.json NEW.json FILE  print FILE with the restored imports
"""
import json, os, re, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from apply_rules import mask_noncode
IMP = re.compile(r"^(?:public\s+|private\s+)?(?:meta\s+)?import\s+(?:all\s+)?([\w.«»']+)", re.M)

def header_imports(src):
    """IMP matches of the header only: imports before the first other command, ignoring comments
    (an `import` line inside a doc comment or later in the file is not an import)."""
    code, out, pos = mask_noncode(src), [], 0
    for line in code.split("\n"):
        s = line.strip()
        if s and s not in ("module", "prelude"):
            m = IMP.match(code, pos)
            if not m or m.start() != pos:
                break
            out.append(m)
        pos += len(line) + 1
    return out

def graph(ws):
    g = {}
    for pkg in os.listdir(os.path.join(ws, ".lake/packages")):
        root = os.path.join(ws, ".lake/packages", pkg)
        for d, _, fs in os.walk(root):
            if "/.lake" in d[len(root):] or "/." in d[len(root):]: continue
            for f in fs:
                if f.endswith(".lean"):
                    p = os.path.join(d, f); m = os.path.relpath(p, root)[:-5].replace("/", ".")
                    try: g[m] = [x.group(1) for x in header_imports(open(p, errors="replace").read(20000))]
                    except OSError: pass
    return g

def closure(g, roots):
    seen, st = set(), list(roots)
    while st:
        m = st.pop()
        if m in seen: continue
        seen.add(m); st.extend(g.get(m, []))
    return seen

def restore(src, old, new):
    """(new_src, added modules); only library modules (keys of the graphs) are considered."""
    hdr = header_imports(src)
    imps = [m.group(1) for m in hdr]
    lib = [m for m in imps if m in old or m in new]
    missing = (closure(old, lib) & new.keys()) - closure(new, lib)
    if not missing: return src, []
    covered = set()
    for m in missing: covered |= closure(new, new[m]) - {m}
    add = sorted(missing - covered)
    last, first = hdr[-1], hdr[0]
    pub = "public " if re.search(r"^module\s*$", src[:first.start()], re.M) else ""
    line_end = src.index("\n", last.end()) if "\n" in src[last.end():] else len(src)
    ins = "".join(f"\n{pub}import {m}" for m in add)
    return src[:line_end] + ins + src[line_end:], add

if __name__ == "__main__":
    if sys.argv[1] == "graph":
        json.dump(graph(sys.argv[2]), open(sys.argv[3], "w"))
    else:
        old, new = (json.load(open(p)) for p in sys.argv[2:4])
        s, add = restore(open(sys.argv[4]).read(), old, new)
        print(s); print("added:", add, file=sys.stderr)
