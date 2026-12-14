#!/usr/bin/env python3
"""Successors for removed or re-stated constants, by type: an old name whose exact type is now
carried by exactly one other new name (that is itself new or changed) is a rename.
  scripts/type_successors.py types-OLD.tsv types-NEW.tsv renames.jsonl > type_renames.jsonl
Inputs from lean/Types.lean (name, kind, type hash, binder signature; older 3-column dumps have
no signature); names already in renames.jsonl are skipped. Finds e.g.
Finsupp.mapDomain_apply -> Finsupp.mapDomain_apply_of_injective (old name reused for a new lemma).
`Expr.hash` is only 32 bits, so a match needs the kind, the hash and (when both dumps have it) the
binder signature to agree, and must be unique in both directions."""
import collections, json, sys


def load(p):
    """name -> (kind, hash, binders or None); binders is None for old 3-column dumps."""
    d = {}
    with open(p, encoding="utf-8") as fh:
        for l in fh:
            f = l.rstrip("\n").split("\t")
            if len(f) < 3:
                continue
            d[f[0]] = (f[1], f[2], f[3] if len(f) > 3 else None)
    return d


def successors(old, new, known=()):
    """Yield {"old", "new", "kind": "type_match", "old_exists"} rows."""
    sig = any(v[2] is not None for v in old.values()) and any(v[2] is not None for v in new.values())
    key = (lambda v: v) if sig else (lambda v: v[:2])
    by_key = collections.defaultdict(list)
    for n, v in new.items():
        if n not in old or key(old[n]) != key(v):
            by_key[key(v)].append(n)
    rows = []
    for n, v in old.items():
        if n in known or (n in new and key(new[n]) == key(v)) or v[0] == "o":
            continue
        c = [m for m in by_key.get(key(v), []) if m != n]
        if len(c) == 1:
            rows.append({"old": n, "new": c[0], "kind": "type_match", "old_exists": n in new})
    claimed = collections.Counter(r["new"] for r in rows)
    yield from (r for r in rows if claimed[r["new"]] == 1)


def main():
    old, new = load(sys.argv[1]), load(sys.argv[2])
    known = {json.loads(l)["old"] for l in open(sys.argv[3])}
    for r in successors(old, new, known):
        print(json.dumps(r))


if __name__ == "__main__":
    main()
