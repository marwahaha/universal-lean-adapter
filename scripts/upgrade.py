#!/usr/bin/env python3
"""Upgrade a Lean project from one Lean/Mathlib version to the next (--from/--to, default v4.33.1 -> v4.34.0):
rules first, then an optional model fallback, with every output accepted only if the target Lean compiles it
with no new forbidden constructs. Rules live in rules/<from>-<to>/.

  scripts/upgrade.py --from v4.33.1 --to v4.34.0 --ws WS_TARGET --src PROJECT_SOURCE --out OUT
                     [--targets A B] [-j 30] [--model-cmd 'CMD'] [--rounds 2] [--overrides DIR]

OUT/src      migrated tree (files that still fail keep their original text)
OUT/build    .oleans of the migrated tree
OUT/model    accepted model fixes (used as overrides on later rounds)
OUT/report.json  per-status counts and the success rate; OUT/failing.jsonl rows {module, after, errors}

--model-cmd is a shell command with {in}, {out}, {from} and {to} placeholders: {in} holds the failing rows {module, after, errors},
and it must write candidates {module, candidate_idx, text} to {out}. Each candidate is compiled against OUT/build;
the first clean one with no new forbidden constructs wins, then blocked dependents are rebuilt."""
import argparse, json, os, re, shutil, subprocess, sys, tempfile, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from lean_worker_pool import LeanWorkerPool
from progress import ProgressTracker, log_line
from reward import forbidden_counts
from compile import run_group
from apply_rules import write_atomic

OK = ("ok", "cached", "unchanged_ok", "ok_cleaned", "unchanged_ok_rules_broke")

def dag(a, rnd, overrides):
    log = os.path.join(a.out, f"build.{rnd}.jsonl")
    for f in ("pairs", "todo"):
        p = os.path.join(a.out, f"{f}.{rnd}.jsonl")
        if os.path.exists(p): os.remove(p)
    n_dag_workers = min(a.j, max(1, a.model_j)) if a.persistent_workers is None else a.persistent_workers
    cmd = [sys.executable, os.path.join(HERE, "dag_build.py"), "--ws", a.ws, "--src", a.src,
           "--out", os.path.join(a.out, "build"), "--targets", *a.targets, "--log", log, "-j", str(a.j),
           "--fd-budget", str(a.fd_budget), "--migrate", a.rules, "--mig-src", os.path.join(a.out, "src"),
           "--pairs", os.path.join(a.out, f"pairs.{rnd}.jsonl"), "--todo", os.path.join(a.out, f"todo.{rnd}.jsonl")]
    if n_dag_workers > 0: cmd += ["--persistent-workers", str(n_dag_workers)]
    if overrides: cmd += ["--overrides", overrides]
    if a.only: cmd += ["--only", a.only]
    subprocess.run(cmd, check=True)
    st = {}
    calls, kernel_s = 0, 0.0
    for l in open(log):
        try: r = json.loads(l)
        except ValueError: continue
        st[r["module"]] = r
        calls += int(r.get("lean_calls", 0))
        kernel_s += float(r.get("kernel_wall_s", 0.0))
    return st, calls, round(kernel_s, 3)

def lean_check_timed(a, module, text, lean_path=None):
    lake = os.path.join(os.environ.get("ELAN_HOME", os.path.expanduser("~/.elan")), "bin", "lake")
    lp = lean_path if lean_path is not None else subprocess.run(
        [lake, "env", "printenv", "LEAN_PATH"], cwd=a.ws, capture_output=True, text=True).stdout.strip()
    root = tempfile.mkdtemp(prefix="up-")
    t0 = time.monotonic()
    try:
        dst = os.path.join(root, *module.split(".")) + ".lean"
        os.makedirs(os.path.dirname(dst)); open(dst, "w").write(text)
        t0 = time.monotonic()
        code, stdout, _, to, _ = run_group(
            [lake, "env", "lean", f"--root={root}", "--json", "-o", os.path.join(root, "o.olean"), dst], a.timeout,
            cwd=a.ws, env={**os.environ, "LEAN_PATH": lp + ":" + os.path.abspath(os.path.join(a.out, "build"))})
        if to:
            return False, ["timeout"], round(time.monotonic() - t0, 3), 1
        kernel_s = round(time.monotonic() - t0, 3)
        errs = []
        for l in stdout.splitlines():
            try: j = json.loads(l)
            except ValueError: continue
            if j.get("severity") == "error":
                pos = j.get("pos") or {}
                errs.append(f'{pos.get("line", 0)}:{pos.get("column", 0)}: ' + j.get("data", "")[:500])
        return code == 0 and not errs, errs, kernel_s, 1
    finally:
        shutil.rmtree(root, ignore_errors=True)

def lean_check(a, module, text):
    ok, errs, _, _ = lean_check_timed(a, module, text)
    return ok, errs

def model_round(a, rnd, todo_rows, mdir):
    """one batch call: --model-cmd gets {in} (rows) and {out} (candidates {module, candidate_idx, text})"""
    inp, outp = os.path.join(a.out, f"model_in.{rnd}.jsonl"), os.path.join(a.out, f"model_out.{rnd}.jsonl")
    with open(inp, "w") as g:
        for r in todo_rows: g.write(json.dumps(r) + "\n")
    if os.path.exists(outp): os.remove(outp)
    metrics_path = outp + ".metrics.json"
    if os.path.exists(metrics_path): os.remove(metrics_path)
    with ProgressTracker(f"upgrade:r{rnd}:sample", total=None, interval_s=15.0, heartbeat_s=30.0) as st:
        st.begin_item(f"model_cmd({len(todo_rows)}_files)")
        subprocess.run(a.model_cmd.format(**{"in": inp, "out": outp, "from": a.from_v, "to": a.to_v}), shell=True, check=True, timeout=a.model_timeout)
        st.end_item(f"model_cmd({len(todo_rows)}_files)")
    sampler_metrics = json.load(open(metrics_path)) if os.path.exists(metrics_path) else {}
    cands = {}
    for l in open(outp):
        try: c = json.loads(l)
        except ValueError: continue
        cands.setdefault(c["module"], []).append(c)
    jobs = []
    for row in todo_rows:
        m = row["module"]
        fb = forbidden_counts(open(os.path.join(a.src, *m.split(".")) + ".lean").read())
        for c in sorted(cands.get(m, []), key=lambda c: c.get("candidate_idx", 0)):
            fa = forbidden_counts(c["text"])
            jobs.append((m, c, any(fa[w] > fb[w] for w in fa)))

    n_workers = max(1, a.model_j) if a.persistent_workers is None else a.persistent_workers
    verify_tracker = ProgressTracker(f"upgrade:r{rnd}:verify", total=len(jobs), interval_s=10.0, heartbeat_s=30.0)
    verify_tracker.start(detail=f"modules={len(todo_rows)} workers={n_workers or a.model_j}")
    if n_workers > 0:
        build_dir = os.path.abspath(os.path.join(a.out, "build"))
        with LeanWorkerPool(Path(a.ws), n_workers, extra_lean_path=build_dir) as pool:
            def check_pool(job):
                tag = f"{job[0]}#{job[1].get('candidate_idx', 0)}"
                verify_tracker.begin_item(tag)
                try:
                    if job[2]:
                        out = (False, None, 0.0, 0, False, 0)
                    else:
                        d = pool.check_detailed(job[0], job[1]["text"], timeout=a.timeout)
                        out = (d["ok"], d["errors"], d["kernel_wall_s"], d["lean_calls"], d["cache_hit"], d["heartbeats"])
                finally:
                    verify_tracker.end_item(tag)
                verify_tracker.step(1, item=tag, extra=f"ok={out[0]} hit={out[4]} hb={out[5]}")
                return out
            try:
                with ThreadPoolExecutor(max(1, a.model_j)) as ex:
                    res = list(ex.map(check_pool, jobs))
            finally:
                verify_tracker.finish()
    else:
        lake = os.path.join(os.environ.get("ELAN_HOME", os.path.expanduser("~/.elan")), "bin", "lake")
        lp = subprocess.run([lake, "env", "printenv", "LEAN_PATH"], cwd=a.ws, capture_output=True, text=True).stdout.strip()
        def check_subproc(job):
            tag = f"{job[0]}#{job[1].get('candidate_idx', 0)}"
            verify_tracker.begin_item(tag)
            try:
                if job[2]:
                    out = (False, None, 0.0, 0, False, 0)
                else:
                    ok, errs, ks, calls = lean_check_timed(a, job[0], job[1]["text"], lean_path=lp)
                    out = (ok, errs, ks, calls, False, 0)
            finally:
                verify_tracker.end_item(tag)
            verify_tracker.step(1, item=tag, extra=f"ok={out[0]}")
            return out
        try:
            with ThreadPoolExecutor(max(1, a.model_j)) as ex:
                res = list(ex.map(check_subproc, jobs))
        finally:
            verify_tracker.finish()

    won, log, accepted = 0, open(os.path.join(a.out, f"model_verified.{rnd}.jsonl"), "w"), set()
    round_calls, round_kernel_s, cache_hits, round_hb = 0, 0.0, 0, 0
    for (m, c, bad), (ok, errs, ks, calls, hit, hb) in zip(jobs, res):
        round_calls += calls
        round_kernel_s += ks
        cache_hits += int(bool(hit))
        round_hb += int(hb)
        rec = {"module": m, "candidate_idx": c.get("candidate_idx"), "ok": ok,
               "kernel_wall_s": ks, "lean_calls": calls, "cache_hit": bool(hit), "heartbeats": int(hb)}
        rec.update({"reason": "forbidden"} if bad else {"errors": errs})
        log.write(json.dumps(rec) + "\n")
        if ok and m not in accepted:
            dst = os.path.join(mdir, *m.split(".")) + ".lean"
            os.makedirs(os.path.dirname(dst), exist_ok=True); write_atomic(dst, c["text"])
            won += 1; accepted.add(m)
    log.close()
    print(f"round {rnd}: model fixed {won}/{len(todo_rows)} (cache_hits={cache_hits}, heartbeats={round_hb})", file=sys.stderr)
    return won, round_calls, round(round_kernel_s, 3), cache_hits, round_hb, sampler_metrics

def overlay(*dirs):
    """merge override dirs (later wins) into one tree for dag_build --overrides"""
    dirs = [d for d in dirs if d and os.path.isdir(d)]
    if len(dirs) <= 1: return dirs[0] if dirs else None
    out = os.path.join(os.path.dirname(dirs[-1]), "overrides.merged")
    shutil.rmtree(out, ignore_errors=True)
    for d in dirs: shutil.copytree(d, out, dirs_exist_ok=True)
    return out

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ws", required=True); ap.add_argument("--src", required=True); ap.add_argument("--out", required=True)
    ap.add_argument("--from", dest="from_v", default="v4.33.1", help="source Lean/Mathlib version")
    ap.add_argument("--to", dest="to_v", default="v4.34.0", help="target Lean/Mathlib version")
    ap.add_argument("--rules", help="rule set (default rules/<from>-<to>)")
    ap.add_argument("--targets", nargs="+", default=["Definitions", "Theorems", "Solutions"])
    ap.add_argument("--only"); ap.add_argument("-j", type=int, default=30); ap.add_argument("--fd-budget", type=int, default=4000000)
    ap.add_argument("--overrides", help="hand fixes, tried before rules")
    ap.add_argument("--model-cmd"); ap.add_argument("--rounds", type=int, default=2)
    ap.add_argument("--model-j", type=int, default=8, help="parallel Lean compiles when verifying model candidates")
    ap.add_argument("--persistent-workers", type=int, default=None,
                    help="persistent Lean workers for candidate/probe verification (default: --model-j; 0 disables)")
    ap.add_argument("--all-candidates", action="store_true", help="no-op: every candidate is compiled (in parallel, --model-j) and logged")
    ap.add_argument("--timeout", type=int, default=900); ap.add_argument("--model-timeout", type=int, default=3600)
    a = ap.parse_args()
    a.rules = a.rules or os.path.join(HERE, "..", "rules", f"{a.from_v}-{a.to_v}")
    if not os.path.isdir(a.rules):
        sys.exit(f"no rule set for {a.from_v} -> {a.to_v}: {a.rules}")
    a.ws, a.src, a.out, a.rules = map(os.path.abspath, (a.ws, a.src, a.out, a.rules))
    os.makedirs(a.out, exist_ok=True)
    mdir = os.path.join(a.out, "model"); os.makedirs(mdir, exist_ok=True)
    t_start = time.monotonic()
    log_line("upgrade", f"START {a.from_v}->{a.to_v} | running initial dag_build (round 0)")
    st, total_calls, total_kernel_s = dag(a, 0, a.overrides)
    total_cache_hits, total_heartbeats = 0, 0
    llm_totals = {"llm_calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
                  "gpu_seconds": 0.0, "num_gpus": 0, "peak_vram_gb": 0.0}
    for rnd in range(1, a.rounds + 1 if a.model_cmd else 1):
        todo = [json.loads(l) for l in open(os.path.join(a.out, f"todo.{rnd-1}.jsonl"))]
        rows = [{"module": r["module"], "after": r["after"], "errors": r["errors"]} for r in todo]
        if not rows:
            log_line("upgrade", f"round {rnd}: 0 failing files remaining; stopping")
            break
        log_line("upgrade", f"round {rnd}: invoking model fallback on {len(rows)} failing files")
        won, m_calls, m_kernel_s, m_hits, m_hb, s_metrics = model_round(a, rnd, rows, mdir)
        total_calls += m_calls
        total_kernel_s += m_kernel_s
        total_cache_hits += m_hits
        total_heartbeats += m_hb
        for k in ("llm_calls", "prompt_tokens", "completion_tokens", "total_tokens"):
            llm_totals[k] += int(s_metrics.get(k, 0))
        llm_totals["gpu_seconds"] = round(llm_totals["gpu_seconds"] + float(s_metrics.get("gpu_seconds", 0.0)), 3)
        llm_totals["num_gpus"] = max(llm_totals["num_gpus"], int(s_metrics.get("num_gpus", 0)))
        llm_totals["peak_vram_gb"] = max(llm_totals["peak_vram_gb"], float(s_metrics.get("peak_vram_gb", 0.0)))
        if not won:
            log_line("upgrade", f"round {rnd}: 0 model fixes accepted; stopping")
            break
        log_line("upgrade", f"round {rnd}: rebuilding DAG dependents after {won} model fixes")
        new, d_calls, d_kernel_s = dag(a, rnd, overlay(a.overrides, mdir))
        total_calls += d_calls
        total_kernel_s += d_kernel_s
        st.update(new)
    for root, _, fs in os.walk(mdir):
        for f in fs:
            m = os.path.relpath(os.path.join(root, f), mdir)[:-len(".lean")].replace(os.sep, ".")
            if st.get(m, {}).get("status") == "fixed_by_override": st[m]["status"] = "fixed_by_model"
    counts = {}
    for r in st.values(): counts[r["status"]] = counts.get(r["status"], 0) + 1
    total_logged = len(st)
    bad = {k: v for k, v in counts.items() if not (k in OK or k.startswith("fixed_by_"))}
    rep = {
        "from": a.from_v, "to": a.to_v, "pair": f"{a.from_v}->{a.to_v}",
        "modules_logged": total_logged, "counts": counts, "failing": sum(bad.values()),
        "wall_seconds": round(time.monotonic() - t_start, 3),
        "lean_calls": total_calls, "kernel_wall_s": round(total_kernel_s, 3),
        "cache_hits": total_cache_hits, "heartbeats": total_heartbeats,
        **llm_totals,
    }
    fail = [m for m, r in st.items() if r["status"] not in OK and not r["status"].startswith("fixed_by_")]
    with open(os.path.join(a.out, "failing.jsonl"), "w") as g:
        for m in sorted(fail): g.write(json.dumps({"module": m, "status": st[m]["status"], "errors": st[m].get("errors"), "by": st[m].get("by")}) + "\n")
    json.dump(rep, open(os.path.join(a.out, "report.json"), "w"), indent=1)
    print(json.dumps(rep))

if __name__ == "__main__":
    main()
