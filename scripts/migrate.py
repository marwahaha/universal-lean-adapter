#!/usr/bin/env python3
"""Migrate files v4.33.1 -> v4.34.0 with the mechanical rules and verify each one.

  scripts/migrate.py --old-env ENV33 --new-env ENV34 --rules RULES --list files.txt --out OUT_DIR

For each file: compile on old (baseline), compile unchanged on new, and if that fails, apply
rules and compile again. Writes OUT_DIR/results.jsonl (one line per file with all three
outcomes) and OUT_DIR/pairs.jsonl ({"file","before","after","errors_before","source"}) for every
file the rules fixed: these are verified training pairs. Files still failing are written
to OUT_DIR/todo.jsonl with their errors, the input set for the model.
"""
import argparse, json, os, sys
sys.path.insert(0, os.path.dirname(__file__))
from compile import compile_one
from apply_rules import Rules, apply, write_atomic
import concurrent.futures as cf

def migrated_path(out, f):
    """OUT/migrated/<f's path relative to the cwd> (absolute path if f lies outside it), so that
    A/Basic.lean and B/Basic.lean do not overwrite each other."""
    rel = os.path.relpath(os.path.abspath(f))
    if rel == os.pardir or rel.startswith(os.pardir + os.sep):
        rel = os.path.abspath(f).lstrip(os.sep)
    return os.path.join(out, "migrated", rel)

def run(f, a, rules):
    old = compile_one(a.old_env, f, a.timeout)
    new = compile_one(a.new_env, f, a.timeout)
    r = {"file": f, "old_ok": old["ok"], "new_ok_unchanged": new["ok"], "errors_unchanged": new["errors"],
         "deprecations_unchanged": len(new["deprecations"])}
    if not old["ok"]:
        r["status"] = "baseline_broken"; r["errors_old"] = old["errors"]; return r, None
    src = open(f, newline="").read()
    fixed, edits, amb = apply(src, rules)
    r["n_edits"], r["n_ambiguous"] = len(edits), len(amb)
    if new["ok"] and not edits:
        r["status"] = "unchanged_ok"; return r, None
    dst = migrated_path(a.out, f)
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    write_atomic(dst, fixed)
    after = compile_one(a.new_env, dst, a.timeout)
    r["rules_ok"], r["errors_after_rules"] = after["ok"], after["errors"]
    r["deprecations_after_rules"] = len(after["deprecations"])
    if after["ok"]:
        r["status"] = "fixed_by_rules" if not new["ok"] else ("ok_cleaned" if edits else "unchanged_ok")
        pair = {"file": f, "before": src, "after": fixed, "errors_before": new["errors"], "edits": edits,
                "source": "rules"}
        return r, pair
    r["status"] = "needs_model" if not new["ok"] else "unchanged_ok_rules_broke"
    return r, None

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--old-env", required=True); ap.add_argument("--new-env", required=True)
    ap.add_argument("--rules", required=True); ap.add_argument("--list", required=True)
    ap.add_argument("--out", required=True); ap.add_argument("-j", type=int, default=2)
    ap.add_argument("--timeout", type=float, default=600)
    a = ap.parse_args()
    a.old_env, a.new_env = os.path.abspath(a.old_env), os.path.abspath(a.new_env)
    os.makedirs(os.path.join(a.out, "migrated"), exist_ok=True)
    rules = Rules(a.rules, {"removed_alias", "new_deprecation", "type_match"})
    files = [l.strip() for l in open(a.list) if l.strip()]
    with open(os.path.join(a.out, "results.jsonl"), "w") as R, open(os.path.join(a.out, "pairs.jsonl"), "w") as P, \
         open(os.path.join(a.out, "todo.jsonl"), "w") as T, cf.ThreadPoolExecutor(a.j) as ex:
        for r, pair in ex.map(lambda f: run(f, a, rules), files):
            R.write(json.dumps(r) + "\n"); R.flush()
            if pair: P.write(json.dumps(pair) + "\n"); P.flush()
            if r["status"] == "needs_model":
                T.write(json.dumps({"file": r["file"], "errors": r["errors_after_rules"]}) + "\n"); T.flush()
            print(r["status"], r["file"], flush=True)

if __name__ == "__main__":
    main()
