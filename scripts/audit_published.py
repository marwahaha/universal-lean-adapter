#!/usr/bin/env python3
"""Read-only audit of the files a run published *changed* (fixed by rules or by the LLM).

For each such file, compares the published text (OUT/migrated_src/<path>) with the original (--src) the
way the streamer's publish guard does (rule_engine.rewrite_problems): sorry & co. added, a declaration
removed or renamed, or a statement changed by anything other than the standard rename/module rules of
the ruleset the file was fixed with (removing a declaration Lean reported as `already declared` is fine;
runs before that was logged show those as flagged too). Compiling is not enough: deleting a theorem or adding a hypothesis
also "fixes" a file. Flagged files are listed with the published files that import them (directly or
not), and their diffs are written to --diff-out.

    python3 scripts/audit_published.py --run-dir out/stream --src ../envs_0df444a.sqf --diff-out audit_diffs.txt

Writes nothing except --diff-out.
"""
import argparse
import difflib
import gzip
import json
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import apply_rules        # noqa: E402
import rule_engine        # noqa: E402
import squashfs_reader    # noqa: E402

CHANGED = ("fixed_by_rules", "fixed_by_llm", "fixed_by_human")


class Originals:
    def __init__(self, src: Path, prefix: str = ""):
        self.arch = (squashfs_reader.SquashFSArchive(src, prefix=prefix)
                     if squashfs_reader.is_squashfs_path(src) else None)
        self.root = None if self.arch else squashfs_reader.resolve_corpus_dir(src)

    def read(self, rel: str) -> str:
        return self.arch.read_text(rel) if self.arch else (self.root / rel).read_text(encoding="utf-8")


def latest_records(run_dir: Path) -> dict[str, dict]:
    """Latest step-2 record per module (batches in order, so a re-check replaces the first pass)."""
    latest = {}
    for p in sorted(run_dir.glob("batches/b_*/step2_logs.jsonl")):
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                latest[r["module"]] = r
    return latest


def dependents(run_dir: Path) -> tuple[dict[str, list[str]], dict[str, str]]:
    """(module -> modules importing it, module -> new_status) from graph_status.jsonl.gz."""
    rev, status = defaultdict(list), {}
    p = run_dir / "graph_status.jsonl.gz"
    if p.is_file():
        with gzip.open(p, "rt", encoding="utf-8") as fh:
            for line in fh:
                r = json.loads(line)
                status[r["module"]] = r.get("new_status")
                for d in r.get("deps") or ():
                    rev[d].append(r["module"])
    return rev, status


def published_dependents(mod: str, rev: dict, status: dict) -> list[str]:
    seen, stack = set(), [mod]
    while stack:
        for d in rev.get(stack.pop(), ()):
            if d not in seen and status.get(d) == "ok":
                seen.add(d)
                stack.append(d)
    return sorted(seen)


class Unreadable(Exception):
    """The original or the published text could not be read: the file was not audited."""


def audit(run_dir: Path, originals: Originals, *, only: set[str] | None = None):
    """Yields (record, problems, original, published) for every changed published file; problems is an
    Unreadable exception instead of a list when the file could not be compared."""
    for mod, r in sorted(latest_records(run_dir).items()):
        if r.get("status") not in CHANGED or (only and mod not in only):
            continue
        pub_path = run_dir / "migrated_src" / r["path"]
        if not pub_path.is_file():
            yield r, Unreadable("published file missing from migrated_src"), "", ""
            continue
        try:
            orig = originals.read(r["path"])
        except Exception as exc:
            yield r, Unreadable(f"cannot read the original: {type(exc).__name__}: {exc}"), "", ""
            continue
        pub = pub_path.read_text(encoding="utf-8")
        ruleset = run_dir / "rulesets" / str(r.get("ruleset") or "")
        base = apply_rules.apply(orig, rule_engine._rules_for(ruleset))[0] if ruleset.is_dir() else orig
        yield r, rule_engine.rewrite_problems(orig, base, pub, r.get("errors_unchanged")), orig, pub


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run-dir", type=Path, required=True, help="the streamer's --out directory")
    ap.add_argument("--src", type=Path, required=True, help="original corpus: tree or .sqsh/.sqf image")
    ap.add_argument("--sqsh-prefix", default="")
    ap.add_argument("--modules", nargs="*", help="audit only these modules")
    ap.add_argument("--diff-out", type=Path, help="write the diffs of flagged files here")
    args = ap.parse_args(argv)

    rev, status = dependents(args.run_dir)
    n, flagged, diffs, unread = 0, [], [], []
    by_kind = defaultdict(int)
    for r, problems, orig, pub in audit(args.run_dir, Originals(args.src, args.sqsh_prefix),
                                        only=set(args.modules) if args.modules else None):
        if isinstance(problems, Unreadable):
            unread.append(f"{r['module']}: {problems}")
            if len(unread) == 3 and n == 0:        # nothing readable so far: a setup problem, not 3 bad files
                print("NOT AUDITED: cannot read the first files:\n  " + "\n  ".join(unread), file=sys.stderr)
                return 2
            continue
        n += 1
        by_kind[r["status"]] += 1
        if not problems:
            continue
        mod = r["module"]
        deps = published_dependents(mod, rev, status)
        ids = sorted({str(e.get("id") or e.get("kind")) for e in r.get("rule_edits") or []})
        flagged.append(mod)
        print(f"FLAG {mod} [{r.get('batch')}, {r['status']}, {r.get('ruleset')}]")
        print(f"     {'; '.join(problems)}")
        print(f"     rules: {', '.join(ids) or '-'}")
        print(f"     published files importing it: {len(deps)}" + (f" ({', '.join(deps[:5])}"
                                                                    f"{', ...' if len(deps) > 5 else ''})" if deps else ""))
        if orig or pub:
            diffs.append("".join(difflib.unified_diff(
                orig.splitlines(True), pub.splitlines(True), f"original/{r['path']}", f"published/{r['path']}")))
    print(f"\naudited {n} changed published files ({dict(by_kind)}); flagged {len(flagged)}")
    if unread:
        print(f"NOT AUDITED: {len(unread)} file(s) could not be read:\n  " + "\n  ".join(unread[:20]))
    if args.diff_out:
        args.diff_out.write_text("\n".join(diffs), encoding="utf-8")
        print(f"diffs of flagged files: {args.diff_out}")
    return 1 if unread else 0


if __name__ == "__main__":
    raise SystemExit(main())
