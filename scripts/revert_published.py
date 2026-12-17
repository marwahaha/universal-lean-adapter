#!/usr/bin/env python3
"""Undo bad rules in a stopped streaming run (rule_gen_loop.py --no-llm, optionally with rule_lab.py).

  --remove-rules ID ...   delete these custom rules (by id) from the rulesets the run continues with:
                          the streamer's current r_<i>, the lab's current l_<j>, and lab/current.
                          Older rulesets stay as they were (history); a .bak copy is kept.
  --modules MOD ...       un-publish these files: they go back to needs_fix and every published file
                          that imports them (directly or not) to blocked, and a re-check of them is
                          queued for the next --resume (with the cleaned ruleset). Their migrated sources and .oleans are deleted, the
                          batch summaries and graph_status.jsonl.gz are corrected, and the releases of the
                          affected batches are rebuilt without them. A batch already pushed to Hugging
                          Face is marked for a new push.

Dry run by default: prints what it would do. Pass --apply to do it. Stop the run first.

    python3 scripts/revert_published.py --run-dir out/stream --step0-dir out/step0_fp \\
        --remove-rules add_Infinite_for_absNorm ... --modules Definitions.X.Y
"""
import argparse
import gzip
import json
import shutil
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pack_topo_tarballs  # noqa: E402

OK_STATUSES = ("unchanged_ok", "fixed_by_rules", "fixed_by_llm", "fixed_by_human")
OLEAN_SUFFIXES = (".olean", ".ilean", ".olean.private", ".olean.server", ".c")


def _read_jsonl(p: Path) -> list[dict]:
    return [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()] if p.is_file() else []


def _write_json(p: Path, obj) -> None:
    tmp = p.with_name(p.name + ".partial")
    tmp.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")
    tmp.replace(p)


def live_rulesets(run: Path) -> list[Path]:
    """The ruleset dirs the run continues with (resume): streamer's current, lab's current, lab/current."""
    out = []
    st = json.loads((run / "loop_state.json").read_text(encoding="utf-8"))
    out.append(run / "rulesets" / f"r_{int(st['current_ruleset_idx']):03d}")
    lab_state = run / "lab" / "lab_state.json"
    if lab_state.is_file():
        out.append(run / "lab" / json.loads(lab_state.read_text(encoding="utf-8"))["current"])
    out.append(run / "lab" / "current")
    return [p for p in dict.fromkeys(out) if (p / "custom_rules.jsonl").is_file()]


def remove_rules(run: Path, ids: set[str], apply: bool) -> None:
    found = set()
    for d in live_rulesets(run):
        p = d / "custom_rules.jsonl"
        rules = _read_jsonl(p)
        keep = [r for r in rules if r.get("id") not in ids]
        gone = sorted({r.get("id") for r in rules} & ids)
        found |= set(gone)
        print(f"rules: {p.relative_to(run)}: remove {len(rules) - len(keep)} ({', '.join(gone) or '-'})")
        if apply and len(keep) != len(rules):
            shutil.copy2(p, p.with_name(f"custom_rules.jsonl.bak-{time.strftime('%Y%m%d-%H%M%S')}"))
            tmp = p.with_name(p.name + ".partial")
            tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in keep), encoding="utf-8")
            tmp.replace(p)
    if ids - found:
        print(f"rules: not found in the live rulesets: {', '.join(sorted(ids - found))}")


def latest_ok_records(run: Path) -> dict[str, dict]:
    """module -> the step-2 record of the batch that published it (latest record per module)."""
    latest = {}
    for p in sorted(run.glob("batches/b_*/step2_logs.jsonl")):
        for r in _read_jsonl(p):
            latest[r["module"]] = r
    return {m: r for m, r in latest.items() if r.get("status") in OK_STATUSES}


def revert_modules(run: Path, step0: Path, mods: list[str], apply: bool, max_bytes: int) -> None:
    state_p = run / "loop_state.json"
    st = json.loads(state_p.read_text(encoding="utf-8"))
    new_status = st["new_status"]
    gs_path = run / "graph_status.jsonl.gz"
    rows = {}
    with gzip.open(gs_path, "rt", encoding="utf-8") as fh:
        for line in fh:
            r = json.loads(line)
            rows[r["module"]] = r
    rev = defaultdict(list)
    for m, r in rows.items():
        for d in r.get("deps") or ():
            rev[d].append(m)

    missing = [m for m in mods if new_status.get(m) != "ok"]
    if missing:
        raise SystemExit(f"not published (new_status != ok): {', '.join(missing)}")
    target = {m: "needs_fix" for m in mods}
    stack = list(mods)
    while stack:
        for d in rev.get(stack.pop(), ()):
            if d not in target and new_status.get(d) == "ok":
                target[d] = "blocked"
                stack.append(d)
    recs = latest_ok_records(run)
    for m, s in sorted(target.items(), key=lambda kv: kv[1] != "needs_fix"):
        r = recs.get(m) or {}
        print(f"revert: {m} [{r.get('batch')}, {r.get('status')}] -> {s}")
    batches = sorted({recs[m]["batch"] for m in target if m in recs})
    print(f"revert: {len(target)} file(s); releases to rebuild: {', '.join(batches) or '-'}")
    hf_p = run / "hf_state.json"
    hf = json.loads(hf_p.read_text(encoding="utf-8")) if hf_p.is_file() else None
    pushed = [b for b in batches if hf and b in hf.get("pushed", [])]
    if pushed:
        print(f"revert: already on Hugging Face, will be pushed again: {', '.join(pushed)} "
              "(check the repo for leftover tarball parts afterwards)")
    if not apply:
        return

    stamp = time.strftime("%Y-%m-%dT%H:%M:%S")
    # 1. loop state, with a re-check of these files queued for the next start (needs_fix ones are compiled
    #    again with the current rules; blocked ones once their imports are ok)
    pending = st.get("recheck_pending") or {}
    for m, s in target.items():
        new_status[m] = s
        d = str((rows.get(m) or recs.get(m) or {}).get("depth", 0))
        if m not in pending.setdefault(d, []):
            pending[d].append(m)
    st["recheck_pending"] = pending
    _write_json(state_p, st)
    # 2. broken bucket: no "tried" hash, so the re-check compiles the file again with the current rules
    with (run / "broken.jsonl").open("a", encoding="utf-8") as fh:
        for m in mods:
            g, r = rows.get(m, {}), recs.get(m, {})
            fh.write(json.dumps({"module": m, "path": g.get("path") or r.get("path"), "depth": g.get("depth", 0),
                                 "deps": g.get("deps", []), "batch": r.get("batch"), "ruleset": r.get("ruleset"),
                                 "errors": [], "errors_original": [], "old_status": g.get("old_status"),
                                 "reverted": stamp}, ensure_ascii=False) + "\n")
    # 3. migrated sources and .oleans (built from, or against, the bad version)
    for m in target:
        rel = (rows.get(m) or recs.get(m) or {}).get("path")
        if not rel:
            continue
        (run / "migrated_src" / rel).unlink(missing_ok=True)
        stem = run / "build_new" / rel[:-len(".lean")]
        for suf in OLEAN_SUFFIXES:
            stem.with_name(stem.name + suf).unlink(missing_ok=True)
    # 4. graph_status.jsonl.gz
    tmp = gs_path.with_name(gs_path.name + ".partial")
    with gzip.open(tmp, "wt", encoding="utf-8") as out:
        for m, r in rows.items():
            if m in target:
                r.update(status=target[m], new_status=target[m], changed=False, fixed_by=None, reverted=stamp)
            out.write(json.dumps(r, ensure_ascii=False) + "\n")
    tmp.replace(gs_path)
    # 5. batch summaries and releases
    by_batch = defaultdict(list)
    for m in target:
        if m in recs:
            by_batch[recs[m]["batch"]].append(m)
    for b, ms in sorted(by_batch.items()):
        b_dir = run / "batches" / b
        sp = b_dir / "batch_summary.json"
        s = json.loads(sp.read_text(encoding="utf-8"))
        for m in ms:
            old = recs[m]["status"]
            s[old] = max(0, int(s.get(old) or 0) - 1)
            s[target[m]] = int(s.get(target[m]) or 0) + 1
        if s.get("broken_new"):
            s["hit_rate"] = round(int(s.get("fixed_by_rules") or 0) / int(s["broken_new"]), 4)
        s.setdefault("reverted", []).extend({"module": m, "to": target[m], "at": stamp} for m in ms)
        _write_json(sp, s)
        rel_dir = Path(s.get("release_dir") or "")
        rel_dir = run / "releases" / rel_dir.name if rel_dir.name else None
        if rel_dir is None or not rel_dir.is_dir():
            print(f"revert: {b}: no release directory found, not rebuilt")
            continue
        logs = _read_jsonl(b_dir / "step2_logs.jsonl")
        keep = [r for r in logs if r.get("status") in OK_STATUSES and r["module"] not in target
                and new_status.get(r["module"]) == "ok"]
        rs = run / "rulesets" / (s.get("ruleset_used") or "")
        extra = [(p, f"ruleset/{p.name}") for p in sorted(rs.iterdir()) if p.is_file()] if rs.is_dir() else []
        extra.append((b_dir / "step2_logs.jsonl", f"logs/{b}_step2_logs.jsonl"))
        shutil.rmtree(rel_dir)
        pack_topo_tarballs.pack_release(
            step0 / "graph.jsonl", run / "migrated_src", rel_dir, rows=keep, build_dir=run / "build_new",
            only_paths={r["path"] for r in keep}, max_bytes=max_bytes, materialize_levels=True, extra_files=extra)
        print(f"revert: {b}: release {rel_dir.name} rebuilt with {len(keep)} file(s)")
    if pushed:
        hf["pushed"] = [b for b in hf["pushed"] if b not in pushed]
        _write_json(hf_p, hf)
    with (run / "reverts.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": stamp, "modules": mods, "targets": target, "batches": batches}) + "\n")


def _job_running() -> bool:
    try:
        out = subprocess.run(["squeue", "--me", "-h", "-o", "%j"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return False
    return any(n.startswith("lean-rul") for n in out.stdout.split())


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run-dir", type=Path, required=True)
    ap.add_argument("--step0-dir", type=Path, default=Path("out/step0_fp"))
    ap.add_argument("--remove-rules", nargs="*", default=[])
    ap.add_argument("--modules", nargs="*", default=[])
    ap.add_argument("--max-tarball-bytes", type=int, default=pack_topo_tarballs.DEFAULT_MAX_BYTES)
    ap.add_argument("--apply", action="store_true", help="make the changes (default: dry run)")
    ap.add_argument("--force", action="store_true", help="skip the check for a running rule-gen job")
    args = ap.parse_args(argv)
    if args.apply and not args.force and _job_running():
        print("a rule-gen job is still running (squeue): stop it first, or pass --force", file=sys.stderr)
        return 2
    if args.modules and not (args.step0_dir / "graph.jsonl").is_file():
        print(f"no {args.step0_dir}/graph.jsonl (pass --step0-dir)", file=sys.stderr)
        return 2
    print("DRY RUN (pass --apply to make the changes)" if not args.apply else "APPLYING")
    if args.remove_rules:
        remove_rules(args.run_dir, set(args.remove_rules), args.apply)
    if args.modules:
        revert_modules(args.run_dir, args.step0_dir, args.modules, args.apply, args.max_tarball_bytes)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
