#!/usr/bin/env python3
"""Take hand-made fixes of files listed in OUT/failures/ into a streaming run.

Each fix (a .lean file; folders are searched, and the corpus path is taken from the part starting at
Definitions/, Theorems/ or Solutions/) is checked without Lean against its original in failures/src:

  - the file is listed in failures/index.jsonl and its category takes fixes (needs_fix, failed);
  - no `sorry`, `admit`, `axiom`, `native_decide` & co. added, no new local imports;
  - no declaration of the original lost (unless Lean reported its name as already declared);
  - no statement changed, beyond the run's own rename rules. A statement change (e.g. a Mathlib name the
    rules do not know yet) is shown and accepted only with --approve-statement-change MODULE, for this
    exact text, after you have read it.

Accepted fixes are copied to OUT/manual_fixes/<path> and appended to OUT/manual_fixes.jsonl. The streamer
(running or resumed) reads that queue between batches, compiles each fix under the new version and, if it
compiles and passes the same checks, publishes the file as `fixed_by_human` and retries the files that were
blocked behind it. Safe to run while the job runs; needs no Lean.

    # fixes from a pull request on the dataset repo
    hf download USER/REPO --repo-type dataset --revision refs/pr/3 --include "contributions/*" --local-dir pr3
    python3 scripts/accept_manual_fix.py --run-dir out/stream pr3/contributions --note "PR #3"
"""
import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import failures      # noqa: E402
import rule_engine   # noqa: E402
from reward import headers  # noqa: E402


def find_fixes(args_paths: list[Path]) -> list[tuple[Path, str | None]]:
    out = []
    for a in args_paths:
        files = sorted(a.rglob("*.lean")) if a.is_dir() else [a]
        for f in files:
            rel = failures.corpus_rel(f.relative_to(a) if a.is_dir() else f)
            out.append((f, rel))
    return out


def check(run: Path, rel: str, text: str, index: dict, ruleset: Path, approve: set[str]) -> tuple[str, list[str]]:
    """('accept' | 'approve' | 'reject', details)."""
    mod = failures.module_of(rel)
    row = index.get(mod)
    if row is None:
        return "reject", ["not listed in failures/index.jsonl (already migrated, or not processed yet)"]
    if not row.get("accepts_fixes"):
        return "reject", [f"category {row.get('category')}: fixes are not taken in"]
    src = run / failures.FAILURES / "src" / rel
    if not src.is_file():
        return "reject", [f"no original in {src}"]
    orig = src.read_text(encoding="utf-8")
    if text == orig:
        return "reject", ["identical to the original"]
    base = rule_engine.apply_rules.apply(orig, rule_engine._rules_for(ruleset))[0]
    probs = rule_engine.rewrite_problems(orig, base, text, row.get("errors_original") or row.get("errors"))
    new_local = failures.local_imports(text) - failures.local_imports(orig)
    if new_local:
        probs.append("imports new local file(s) " + ", ".join(sorted(new_local)))
    hard = [p for p in probs if not p.startswith("changes the statement")]
    if hard:
        return "reject", hard
    if probs:
        hb, ht = headers(base), headers(text)
        diff = [line for n in hb if n in ht and hb[n] != ht[n]
                for line in (f"{n}:", f"  - {hb[n]}", f"  + {ht[n]}")]
        if mod not in approve:
            return "approve", probs + diff
        return "accept", ["statement change approved:"] + diff
    return "accept", []


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run-dir", type=Path, required=True, help="the streamer's --out directory")
    ap.add_argument("fixes", type=Path, nargs="+", help=".lean files or folders mirroring the corpus paths")
    ap.add_argument("--approve-statement-change", nargs="*", default=[], metavar="MODULE",
                    help="accept the shown statement change of these modules (for this exact text)")
    ap.add_argument("--note", default="", help="where the fixes come from (kept in the queue)")
    ap.add_argument("--dry-run", action="store_true", help="check only")
    args = ap.parse_args(argv)

    run = args.run_dir
    idx_p = run / failures.FAILURES / "index.jsonl"
    if not idx_p.is_file():
        print(f"no {idx_p}: run the streamer with this version first", file=sys.stderr)
        return 2
    index = {r["module"]: r for r in map(json.loads, idx_p.read_text(encoding="utf-8").splitlines()) if r}
    st = json.loads((run / "loop_state.json").read_text(encoding="utf-8"))
    ruleset = run / "rulesets" / f"r_{int(st['current_ruleset_idx']):03d}"
    approve = set(args.approve_statement_change)

    n_ok = n_bad = 0
    for path, rel in find_fixes(args.fixes):
        if rel is None:
            print(f"REJECT {path}: not under Definitions/, Theorems/ or Solutions/")
            n_bad += 1
            continue
        text = path.read_text(encoding="utf-8")
        verdict, details = check(run, rel, text, index, ruleset, approve)
        mod = failures.module_of(rel)
        if verdict == "approve":
            print(f"NEEDS APPROVAL {mod}: read the statement change; if it is right, run again with "
                  f"--approve-statement-change {mod}")
        else:
            print(f"{'ACCEPT' if verdict == 'accept' else 'REJECT'} {mod}")
        for d in details:
            print(f"  {d}")
        if verdict != "accept":
            n_bad += 1
            continue
        n_ok += 1
        if args.dry_run:
            continue
        dst = run / failures.MANUAL_DIR / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(text, encoding="utf-8")       # the file first: the streamer reads complete queue lines only
        with (run / failures.MANUAL_QUEUE).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"module": mod, "path": rel, "sha1": failures.sha1(text),
                                 "at": time.strftime("%Y-%m-%dT%H:%M:%S"), "note": args.note,
                                 "statement_change_approved": mod in approve}, ensure_ascii=False) + "\n")
    print(f"\n{n_ok} accepted{' (dry run: nothing queued)' if args.dry_run else ' and queued'}, {n_bad} not")
    return 0 if n_bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
