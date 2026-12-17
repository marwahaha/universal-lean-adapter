#!/usr/bin/env python3
"""OUT/failures/: the files a run could not migrate, kept up to date after every batch, so that people can
fix some by hand (scripts/accept_manual_fix.py takes their fixes back in).

    failures/index.jsonl           one row per file not migrated, most-blocking first
    failures/src/<path>            its original (from_v) source
    failures/after_rules/<path>    what the current rules make of it, when they change something
    failures/README.md             how to fix a file and submit it

Categories: `needs_fix` (compiles under from_v, breaks under to_v, the rules do not fix it), `failed`
(timeout / memory cap / crash), `original_broken` (already fails under from_v: listed, but fixes are not
taken in). Files merely `blocked` by a failing import are not listed; each row says how many it blocks.

Manual fixes: accept_manual_fix.py writes OUT/manual_fixes/<path> and appends a line to
OUT/manual_fixes.jsonl; the streamer (rule_gen_loop.py) reads that queue between batches, re-checks the file
with the fix and publishes it as `fixed_by_human` if it compiles and keeps every statement.
"""
import gzip
import hashlib
import json
import re
from collections import defaultdict
from pathlib import Path

FAILURES = "failures"
MANUAL_DIR = "manual_fixes"
MANUAL_QUEUE = "manual_fixes.jsonl"
TARGETS = ("Definitions", "Theorems", "Solutions")
ACCEPTS_FIXES = ("needs_fix", "failed")
_ORDER = {"needs_fix": 0, "failed": 1, "original_broken": 2}
_IMPORT = re.compile(r"^\s*(?:(?:public|private)\s+)?(?:meta\s+)?import\s+(?:all\s+)?([\w.'«»]+)", re.M)


def sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def category(new_status: str | None, status: str | None) -> str | None:
    """Failure category of a file, or None if it is migrated, blocked, or still pending."""
    if new_status in (None, "ok", "blocked"):
        return None
    if new_status == "needs_fix":
        return "needs_fix"
    if str(new_status).startswith("source_") or str(status or "").startswith("source_"):
        return "original_broken"
    return "failed"


def local_imports(text: str) -> set[str]:
    return {m for m in _IMPORT.findall(text) if m.split(".")[0] in TARGETS}


def module_of(rel: str) -> str:
    return rel[:-len(".lean")].replace("/", ".")


def corpus_rel(path: Path) -> str | None:
    """Corpus-relative path (Definitions/...lean) of a file anywhere under a folder mirroring the corpus."""
    parts = path.as_posix().split("/")
    for i, p in enumerate(parts):
        if p in TARGETS:
            return "/".join(parts[i:])
    return None


def read_manual_queue(out_dir: Path, offset: int = 0) -> tuple[list[dict], int]:
    """Entries of OUT/manual_fixes.jsonl from byte `offset` on (complete lines only), and the new offset."""
    p = out_dir / MANUAL_QUEUE
    if not p.is_file():
        return [], offset
    with p.open("rb") as fh:
        fh.seek(offset)
        data = fh.read()
    end = data.rfind(b"\n") + 1
    out = []
    for line in data[:end].splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out, offset + end


def _latest_step2(out_dir: Path, wanted: dict[str, str], cache: dict) -> dict[str, dict]:
    """module -> its record in the batch graph_status names (wanted: module -> batch)."""
    by_batch = defaultdict(set)
    for m, b in wanted.items():
        by_batch[b].add(m)
    out = {}
    for b, mods in by_batch.items():
        if b not in cache:
            p = out_dir / "batches" / str(b) / "step2_logs.jsonl"
            recs = {}
            if p.is_file():
                for line in p.read_text(encoding="utf-8").splitlines():
                    if line.strip():
                        r = json.loads(line)
                        recs[r["module"]] = r
            cache[b] = recs
        out.update({m: cache[b][m] for m in mods if m in cache[b]})
    return out


def _latest_broken(out_dir: Path, mods: set[str]) -> dict[str, dict]:
    out = {}
    p = out_dir / "broken.jsonl"
    if p.is_file():
        with p.open(encoding="utf-8") as fh:
            for line in fh:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if r.get("module") in mods:
                    out[r["module"]] = r
    return out


def update(out_dir: Path, *, read_originals, rulesets_dir: Path, file_url=None,
           batch_logs: list[dict] | None = None) -> dict:
    """Rebuild OUT/failures/ from graph_status.jsonl.gz (the truth about every file's latest state).
    read_originals(paths) -> {path: text} is only called for sources not exported yet.
    Returns counts per category."""
    import rule_engine  # late: rule_engine pulls in apply_rules

    fdir = out_dir / FAILURES
    gs = out_dir / "graph_status.jsonl.gz"
    rows, rev, status = {}, defaultdict(list), {}
    if gs.is_file():
        with gzip.open(gs, "rt", encoding="utf-8") as fh:
            for line in fh:
                r = json.loads(line)
                status[r["module"]] = r.get("new_status")
                for d in r.get("deps") or ():
                    rev[d].append(r["module"])
                cat = category(r.get("new_status"), r.get("status"))
                if cat:
                    rows[r["module"]] = (cat, r)
    old_index = {}
    if (fdir / "index.jsonl").is_file():
        for line in (fdir / "index.jsonl").read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                old_index[r["module"]] = r

    cache = {}
    if batch_logs:
        tag = batch_logs[0].get("batch")
        cache[tag] = {r["module"]: r for r in batch_logs}
    # Only rows that are new or were processed again since the last export are looked up (the logs of
    # every batch would make each export slower than the last).
    fresh = {m: g.get("batch") for m, (_, g) in rows.items()
             if (old_index.get(m) or {}).get("batch") != g.get("batch") or "errors" not in old_index.get(m, {})}
    step2 = _latest_step2(out_dir, fresh, cache)
    broken = _latest_broken(out_dir, {m for m, (c, _) in rows.items() if c == "needs_fix" and m in fresh})
    manual = {}
    for e in read_manual_queue(out_dir)[0]:
        manual[e.get("module")] = e

    src_dir, ar_dir = fdir / "src", fdir / "after_rules"
    paths = {m: g.get("path") for m, (_, g) in rows.items() if g.get("path")}
    missing = [p for p in paths.values() if not (src_dir / p).is_file()]
    if missing:
        for rel, text in (read_originals(missing) or {}).items():
            if text is not None:
                (src_dir / rel).parent.mkdir(parents=True, exist_ok=True)
                (src_dir / rel).write_text(text, encoding="utf-8")
    keep = set(paths.values())
    for d in (src_dir, ar_dir):           # drop files that are no longer failing
        if d.is_dir():
            for p in list(d.rglob("*.lean")):
                if p.relative_to(d).as_posix() not in keep:
                    p.unlink()

    out_rows, counts = [], defaultdict(int)
    for m, (cat, g) in rows.items():
        rel = g.get("path")
        rec = step2.get(m) or {}
        br = broken.get(m) or {}
        prev = old_index.get(m) or {}
        reuse = m not in fresh
        # blocked files behind this one (directly or not)
        seen, stack = set(), [m]
        while stack:
            for d in rev.get(stack.pop(), ()):
                if d not in seen and status.get(d) == "blocked":
                    seen.add(d)
                    stack.append(d)
        row = {
            "module": m, "path": rel, "category": cat, "status": g.get("status"), "blocks": len(seen),
            "batch": g.get("batch"),
            "ruleset": prev.get("ruleset") if reuse else (br.get("ruleset") or g.get("ruleset")),
            "errors": prev.get("errors", []) if reuse else [str(e) for e in (
                br.get("errors") or rec.get("final_errors") or rec.get("new_errors") or rec.get("old_errors") or [])][:20],
            "errors_original": prev.get("errors_original", []) if reuse else [str(e) for e in (
                br.get("errors_original") or rec.get("errors_unchanged") or [])][:20],
            "rules_applied": prev.get("rules_applied", []) if reuse else sorted(
                {str(e.get("id") or e.get("kind")) for e in rec.get("rule_edits") or []}),
            "source": f"failures/src/{rel}" if rel and (src_dir / rel).is_file() else None,
            "accepts_fixes": cat in ACCEPTS_FIXES,
        }
        if file_url and rel:
            row["formalpedia_url"] = file_url(rel)
        if m in manual:
            tried = (prev.get("manual_fix") or {}) if reuse else (rec.get("manual_fix") or {})
            tried = {k: v for k, v in tried.items() if k != "submitted"}
            if manual[m].get("at") != (prev.get("manual_fix") or {}).get("submitted") and reuse:
                tried = {}                       # submitted again since the last attempt
            row["manual_fix"] = {"submitted": manual[m].get("at"), **(tried or {"result": "pending"})}
        # what the rules make of it (a head start for a manual fix)
        if cat == "needs_fix" and row["source"]:
            ar = ar_dir / rel
            if (prev.get("batch"), prev.get("ruleset")) != (row["batch"], row["ruleset"]) or not prev:
                orig = (src_dir / rel).read_text(encoding="utf-8")
                rs = rulesets_dir / str(row["ruleset"] or "")
                text = rule_engine.safe_apply_ruleset(orig, rs, row["errors_original"])[0] if rs.is_dir() else orig
                if text != orig:
                    ar.parent.mkdir(parents=True, exist_ok=True)
                    ar.write_text(text, encoding="utf-8")
                else:
                    ar.unlink(missing_ok=True)
            if ar.is_file():
                row["after_rules"] = f"failures/after_rules/{rel}"
        out_rows.append(row)
        counts[cat] += 1
    out_rows.sort(key=lambda r: (-r["blocks"], _ORDER[r["category"]], r["module"]))
    fdir.mkdir(parents=True, exist_ok=True)
    tmp = fdir / "index.jsonl.partial"
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in out_rows), encoding="utf-8")
    tmp.replace(fdir / "index.jsonl")
    (fdir / "README.md").write_text(render_readme(dict(counts), sum(r["blocks"] for r in out_rows)), encoding="utf-8")
    return dict(counts)


def render_readme(counts: dict, blocked: int) -> str:
    n = sum(counts.values())
    return f"""# Files not migrated

{n:,} file(s): {counts.get('needs_fix', 0):,} *needs fix*, {counts.get('failed', 0):,} *failed*,
{counts.get('original_broken', 0):,} *original broken*. They block {blocked:,} other file(s) that import them.
This folder is rebuilt with every batch: a file leaves it once it is migrated.

- `index.jsonl`: one row per file, the ones blocking most files first: `module`, `path`, `category`,
  `blocks` (files waiting on it), `errors` (Lean's errors after the rules), `errors_original` (errors of
  the unchanged file), `rules_applied`, `source`, `after_rules`, `formalpedia_url`, `accepts_fixes`, and
  `manual_fix` (state of a submitted fix).
- `src/<path>`: the original source. `after_rules/<path>`: the same file after the current rewrite rules
  (when they change it), often a better starting point.

Categories: **needs fix** compiles under the old version and breaks under the new one, and the rewrite
rules do not fix it; **failed** hit a timeout or the memory cap; **original broken** already fails under
the old version (listed for completeness; fixes are not taken in).

## Fixing a file

A fix is accepted if it

1. compiles under the new Lean/Mathlib version, against the files it imports as already migrated;
2. keeps every declaration (names and statements) of the original: change proofs, not theorems. Renaming
   a Mathlib name that no longer exists inside a statement is reviewed by a maintainer. Deleting or renaming
   one of the file's own declarations is accepted only when Lean reports it as *already declared* (the
   library now provides it);
3. adds no `sorry`, `admit`, `axiom`, `native_decide` or similar, and imports no new local files.

To submit, open a pull request on this dataset that adds the fixed file as `contributions/<path>` (same
path as in `src/`). A maintainer checks it with `scripts/accept_manual_fix.py`; the pipeline then compiles it,
publishes it as *fixed by hand* in the next batch and retries the files that were waiting on it.
"""

