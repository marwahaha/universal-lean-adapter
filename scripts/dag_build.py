#!/usr/bin/env python3
"""Build a corpus of Lean files in import (DAG) order with bounded, fd-aware concurrency.

  scripts/dag_build.py --ws WS --src CORPUS --out BUILD [-j 96] [--targets Definitions Theorems Solutions]
                       [--log build.jsonl] [--only FILE_LIST] [--shard K/N]

Each corpus module `T.X` (file CORPUS/T/X.lean) is compiled with
`lean --root=CORPUS -o BUILD/T/X.olean -i BUILD/T/X.ilean`, Mathlib coming from the Lake
workspace WS. A module starts once every corpus module it imports has built; modules whose
dependencies failed are recorded as blocked. Existing .olean files are reused (resume).
Lake is not used because it has no job limit, and Lean keeps every imported .olean open:
a 144-way build exhausts the node's system-wide file table (fs.file-max=131072 on grace).
Here a process is only started while the system file count is below --fd-budget.
"""
import argparse, concurrent.futures as cf, heapq, json, os, re, subprocess, sys, threading, time, zlib
from pathlib import Path
import shutil

IMPORT = re.compile(r"^\s*(?:public\s+)?(?:meta\s+)?import\s+(?:all\s+)?(\S+)")
CORPUS_PREFIXES = ("Definitions.", "Theorems.", "Solutions.")

def imports(path):
    deps, in_comment = [], False
    with open(path, encoding="utf-8", errors="replace", newline="") as f:
        for line in f:
            s = line.strip()
            if in_comment:
                in_comment = "-/" not in s
                continue
            if s.startswith("/-"):
                in_comment = "-/" not in s[2:]
                continue
            if not s or s.startswith("--") or s == "module" or s.startswith("prelude"):
                continue
            m = IMPORT.match(line)
            if not m:
                break
            deps.append(m.group(1))
    return [d for d in deps if d.startswith(CORPUS_PREFIXES)]

FILE_NR = "/proc/sys/fs/file-nr"

def files_used():
    """System-wide open file count, or 0 where /proc is unavailable (e.g. macOS): no budgeting."""
    try:
        with open(FILE_NR) as f:
            return int(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return 0

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ws", required=True); ap.add_argument("--src", required=True)
    ap.add_argument("--out", required=True); ap.add_argument("-j", type=int, default=96)
    ap.add_argument("--targets", nargs="+", default=["Definitions", "Theorems", "Solutions"])
    ap.add_argument("--only", help="build only these files (paths relative to --src) and their deps")
    ap.add_argument("--migrate", metavar="RULES", help="build on the new version: compile each module unchanged, then with "
                    "scripts/apply_rules.py edits, from a mirror tree --mig-src; verified rule fixes go to --pairs, failures to --todo")
    ap.add_argument("--overrides", help="dir of hand/model fixes (Module/Path.lean), tried instead of the rules when present")
    ap.add_argument("--mig-src"); ap.add_argument("--pairs"); ap.add_argument("--todo")
    ap.add_argument("--shard", help="K/N: build only the unimported modules with crc32 %% N == K, and their deps")
    ap.add_argument("--log"); ap.add_argument("--timeout", type=int, default=900)
    ap.add_argument("--log-cached", action="store_true", help="include reused .olean modules in the log")
    ap.add_argument("--keep-unchanged", action="store_true", help="skip migration rules for unchanged successes")
    ap.add_argument("--omit-ilean", action="store_true", help="do not write editor artifacts")
    ap.add_argument("--min-free-gib", type=int, default=0, help="stop launching builds below this free disk space")
    ap.add_argument("--read-only-workspace", action="store_true", help="resolve installed Lean and Lake artifacts without running Lake")
    ap.add_argument("--fd-budget", type=int, default=100000)
    ap.add_argument("--stagger", type=float, default=0.3, help="seconds between process starts once file-nr passes half of --fd-budget")
    ap.add_argument("--fd-per-launch", type=int, default=25000,
                    help="files a starting lean is assumed to open (all imported .oleans), counted against --fd-budget "
                         "until it has run --fd-settle seconds or exited, so parallel threads cannot all pass the check at once")
    ap.add_argument("--fd-settle", type=float, default=5.0, help="seconds after start before file-nr reflects a lean process")
    ap.add_argument("--persistent-workers", type=int, default=0,
                    help="keep N persistent Lean workers warm for migration probes before emitting .olean")
    ap.add_argument("--progress-every", type=float, default=15.0,
                    help="seconds between timestamped progress bar lines on stderr")
    a = ap.parse_args()
    src, out = os.path.abspath(a.src), os.path.abspath(a.out)
    env = dict(os.environ)
    if a.read_only_workspace:
        workspace = Path(a.ws).resolve()
        origin, version = (workspace / "lean-toolchain").read_text().strip().split(":", 1)
        elan = Path(env.get("ELAN_HOME", Path.home() / ".elan"))
        lean = str(elan / "toolchains" / (origin.replace("/", "--") + "---" + version) / "bin" / "lean")
        if not os.access(lean, os.X_OK):
            ap.error(f"expected an installed Lean executable: {lean}")
        libraries = sorted((workspace / ".lake" / "packages").glob("*/.lake/build/lib/lean"))
        if not any((p / "Mathlib.olean").is_file() for p in libraries):
            ap.error("expected a cached Mathlib build in the read-only workspace")
        lp = os.pathsep.join(map(str, libraries))
    else:
        lp = subprocess.run(["lake", "env", "printenv", "LEAN_PATH"], cwd=a.ws, capture_output=True, text=True, check=True).stdout.strip()
        lean = subprocess.run(["lake", "env", "sh", "-c", "command -v lean"], cwd=a.ws, capture_output=True, text=True, check=True).stdout.strip()
    env["LEAN_PATH"] = out + ":" + lp

    t0 = time.time(); deps = {}
    if a.only and not a.shard:
        seen = set()
        with open(a.only) as paths:
            todo = [l.strip()[:-5].replace("/", ".") for l in paths if l.strip()]
        while todo:
            m = todo.pop()
            if m in seen or m.split(".")[0] not in a.targets:
                continue
            seen.add(m)
            source = os.path.join(src, *m.split(".")) + ".lean"
            if os.path.isfile(source):
                deps[m] = imports(source)
                todo.extend(deps[m])
    else:
        for t in a.targets:
            d = os.path.join(src, t)
            for directory, _, files in os.walk(d):
                for fn in files:
                    if fn.endswith(".lean"):
                        path = os.path.join(directory, fn)
                        deps[os.path.relpath(path, src)[:-5].replace(os.sep, ".")] = imports(path)
    print(f"scanned {len(deps)} modules in {time.time()-t0:.0f}s", file=sys.stderr, flush=True)
    roots = None
    if a.only:
        roots = [l.strip()[:-5].replace("/", ".") for l in open(a.only) if l.strip()]
    if a.shard:
        k, n = map(int, a.shard.split("/"))
        imported = {d for ds in deps.values() for d in ds}
        roots = [m for m in (roots or deps) if m not in imported and zlib.crc32(m.encode()) % n == k]
    if roots is not None:
        want, stack = set(), roots
        while stack:
            m = stack.pop()
            if m in want or m not in deps: continue
            want.add(m); stack.extend(deps[m])
        deps = {m: deps[m] for m in want}
    rdeps = {m: [] for m in deps}
    for m, ds in deps.items():
        for d in ds:
            if d in rdeps: rdeps[d].append(m)
    path = lambda m, ext: os.path.join(out, *m.split(".")) + ext
    srcp = lambda m: os.path.join(src, *m.split(".")) + ".lean"
    log = open(a.log or os.path.join(out, "build.jsonl"), "a")
    state, pending, ready = {}, {}, []
    for m, ds in deps.items():
        missing = [d for d in ds if d not in deps]
        if missing:
            state[m] = "missing"; log.write(json.dumps({"module": m, "status": "missing_dep", "missing": missing}) + "\n")
    def push(m): heapq.heappush(ready, (-len(rdeps[m]), m))
    for m, ds in deps.items():
        if m in state: continue
        pending[m] = sum(1 for d in ds if d in deps)
        if pending[m] == 0: push(m)
    launch = threading.Lock()
    fd_budgeting = os.path.exists(FILE_NR)
    inflight, inflight_lock = {}, threading.Lock()   # launch token -> time its fd reservation lapses

    def reserved_fds():
        now = time.monotonic()
        with inflight_lock:
            return a.fd_per_launch * sum(1 for t in inflight.values() if t > now)

    rules = None
    if a.migrate:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        from apply_rules import Rules, apply, rule_versions, write_atomic
        rules = Rules(a.migrate, {"removed_alias", "new_deprecation", "type_match"})
        from import_closure import restore
        versions = rule_versions(a.migrate)
        ip = [os.path.join(a.migrate, f"imports-{v}.json") for v in versions]
        imp = tuple(json.load(open(q)) for q in ip) if all(map(os.path.exists, ip)) else None
        import decl_imports
        didx = decl_imports.load(a.migrate)
        fixers = decl_imports.fixers_for_pair(versions, didx)
        mig = os.path.abspath(a.mig_src)
        pairs = open(a.pairs or os.path.join(out, "pairs.jsonl"), "a"); todo = open(a.todo or os.path.join(out, "todo.jsonl"), "a")
    ARTS = (".olean", ".ilean", ".olean.server", ".olean.private")

    slow = threading.Semaphore(2)
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from progress import ProgressTracker, log_line
    worker_pool = None
    if a.persistent_workers > 0:
        log_line("dag_build", f"initializing {a.persistent_workers} persistent Lean workers (ws={a.ws})")
        from lean_worker_pool import LeanWorkerPool
        worker_pool = LeanWorkerPool(Path(a.ws), a.persistent_workers, lean_bin=lean, env=env)
    tracker = ProgressTracker("dag_build", total=len(pending), interval_s=a.progress_every,
                              heartbeat_s=max(30.0, a.progress_every * 2))

    def lean_run(m, root, pre):
        cmd = [lean, f"--root={root}", "--json", "-o", pre + ".olean"]
        if not a.omit_ilean:
            cmd += ["-i", pre + ".ilean"]
        cmd.append(os.path.join(root, *m.split(".")) + ".lean")
        calls, kernel_s = 0, 0.0
        for attempt in range(6):
            token = object()
            with launch:
                if a.min_free_gib and shutil.disk_usage(out).free < a.min_free_gib * 1024**3:
                    raise RuntimeError(f"stopping build below {a.min_free_gib} GiB free")
                if fd_budgeting:
                    # file-nr lags a starting lean by seconds: count recent launches by estimate
                    while files_used() + reserved_fds() > a.fd_budget:
                        time.sleep(0.5)
                    if files_used() + reserved_fds() > a.fd_budget // 2:   # near the cap: let file-nr catch up between starts
                        time.sleep(a.stagger)
                with inflight_lock:
                    inflight[token] = time.monotonic() + a.fd_settle
            t = time.monotonic()
            calls += 1
            try:
                p = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=a.timeout)
                kernel_s += time.monotonic() - t
                outp, code = p.stdout + p.stderr, p.returncode
            except subprocess.TimeoutExpired:
                kernel_s += time.monotonic() - t
                outp, code = "timeout", -1
                with slow:   # load-induced timeouts: one retry with 3x budget, few at a time
                    t_retry = time.monotonic()
                    calls += 1
                    with inflight_lock:
                        inflight[token] = time.monotonic() + a.fd_settle
                    try:
                        p = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=3 * a.timeout)
                        outp, code = p.stdout + p.stderr, p.returncode
                    except subprocess.TimeoutExpired:
                        pass
                    kernel_s += time.monotonic() - t_retry
            finally:
                with inflight_lock:
                    inflight.pop(token, None)
            if "Too many open files" not in outp:
                break
            time.sleep(5 * (attempt + 1))
        errs = []
        for line in outp.splitlines():
            try:
                j = json.loads(line)
                if j.get("severity") == "error":
                    pos = j.get("pos") or {}
                    errs.append(f'{pos.get("line", 0)}:{pos.get("column", 0)}: ' + j.get("data", "")[:500])
            except json.JSONDecodeError:
                if line.strip(): errs.append(line.strip()[:500])
        ok = code == 0 and not any(True for _ in errs if _)
        if not ok:
            for ext in ARTS:
                try: os.remove(pre + ext)
                except FileNotFoundError: pass
        if code < -1:
            return "infrastructure", round(kernel_s, 3), errs or [f"Lean exited {code}"], calls
        return ("ok" if ok else ("timeout" if code == -1 else "error")), round(kernel_s, 3), errs, calls

    def probe_run(m, text, root, pre):
        """Use persistent worker pool for fast fail/pass probing; emit .olean once on pass."""
        if worker_pool is None:
            st, secs, errs, calls = lean_run(m, root, pre)
            return st, secs, errs, calls, 0
        d = worker_pool.check_detailed(m, text, timeout=a.timeout)
        hb = d["heartbeats"]
        if not d["ok"]:
            st = "timeout" if d["errors"] == ["timeout"] else "error"
            return st, d["kernel_wall_s"], d["errors"], d["lean_calls"], hb
        st, s_emit, e_emit, c_emit = lean_run(m, root, pre)
        return st, round(d["kernel_wall_s"] + s_emit, 3), e_emit, d["lean_calls"] + c_emit, hb

    def record_rule_status(m, status):
        if a.keep_unchanged:
            temporary = Path(path(m, ".status.partial"))
            temporary.write_text(status)
            temporary.replace(path(m, ".status"))

    def build(m):
        tracker.begin_item(m)
        try:
            return _build_inner(m)
        finally:
            tracker.end_item(m)

    def _build_inner(m):
        if os.path.exists(path(m, ".olean")):
            if not (rules and a.keep_unchanged):
                return m, "cached", 0.0, [], None, 0, 0
            provenance = Path(path(m, ".status"))
            if provenance.is_file():
                return m, provenance.read_text(), 0.0, [], None, 0, 0
        os.makedirs(os.path.dirname(path(m, "")), exist_ok=True)
        if not rules:
            st, secs, errs, calls, hb = probe_run(m, open(srcp(m), newline="").read(), src, path(m, "")) if worker_pool else (*lean_run(m, src, path(m, "")), 0)
            return m, st, secs, errs[:5], None, calls, hb
        dst = os.path.join(mig, *m.split(".")) + ".lean"
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        before = open(srcp(m), newline="").read()
        write_atomic(dst, before)
        # Candidates must sit at dst (lean takes the module name from --root=mig), so they are tried
        # there; unless one is accepted, dst gets `before` back on every exit, including an
        # exception or interrupt mid-trial, so a resumed run never finds an unverified candidate.
        accepted = False
        try:
            st0, secs, errs0, calls, hb = probe_run(m, before, mig, path(m, ""))
            if a.keep_unchanged and st0 == "ok":
                record_rule_status(m, "unchanged_ok")
                return m, "unchanged_ok", secs, [], None, calls, hb
            fixed, edits, _ = apply(before, rules)
            source = "rules"
            ov = a.overrides and os.path.join(a.overrides, *m.split(".")) + ".lean"
            if ov and os.path.exists(ov):
                fixed, edits, source = open(ov, newline="").read(), ["override"], "override"
            cands = [(fixed, edits, source)] if edits else []
            if st0 != "ok" and imp:
                restored, added = restore(fixed if edits else before, *imp)
                if added:
                    cands.append((restored, edits + [{"kind": "imports", "added": added}], source + "+imports" if edits else "imports"))
            st1, errs1 = st0, errs0
            for text, ed, how in cands:
                write_atomic(dst, text)
                st1, s1, errs1, c1, h1 = probe_run(m, text, mig, path(m, ".rules"))
                secs += s1; calls += c1; hb += h1
                if st1 == "ok":
                    status = "ok_cleaned" if st0 == "ok" else "fixed_by_" + how.replace("+", "_")
                    record_rule_status(m, status)
                    for ext in ARTS:
                        if os.path.exists(path(m, ".rules" + ext)): os.replace(path(m, ".rules" + ext), path(m, ext))
                    accepted = True
                    pair = {"file": m, "before": before, "after": text, "errors_before": errs0, "edits": ed, "source": how}
                    return m, status, round(secs, 3), [], {"pair": pair}, calls, hb
            text, ed = (cands[-1][0], cands[-1][1]) if cands else (before, [])
            if didx and st0 != "ok":
                text, ed, how = cands[-1] if cands else (before, [], "")
                tried = set()
                for _ in range(6):
                    text, added = decl_imports.add(text, errs1, didx)
                    kind, dropped = "decl_imports", []
                    if not added:
                        for kind, fx in fixers:
                            new, dropped = fx(text, errs1, didx)
                            key = (kind, hash(new))
                            if dropped and new != text and key not in tried:
                                tried.add(key); text = new; break
                            dropped = []
                    if not added and not dropped: break
                    ed = ed + [{"kind": "decl_imports", "added": added} if added else {"kind": kind, "lines": dropped}]
                    write_atomic(dst, text)
                    st1, s1, errs1, c1, h1 = probe_run(m, text, mig, path(m, ".rules"))
                    secs += s1; calls += c1; hb += h1
                    if st1 == "ok":
                        how = (how + "+" if how else "") + "errfix"
                        status = "fixed_by_" + how.replace("+", "_")
                        record_rule_status(m, status)
                        for ext in ARTS:
                            if os.path.exists(path(m, ".rules" + ext)): os.replace(path(m, ".rules" + ext), path(m, ext))
                        accepted = True
                        pair = {"file": m, "before": before, "after": text, "errors_before": errs0, "edits": ed, "source": how}
                        return m, status, round(secs, 3), [], {"pair": pair}, calls, hb
            if st0 == "ok":
                return m, ("unchanged_ok_rules_broke" if cands else "unchanged_ok"), round(secs, 3), errs1[:5], None, calls, hb
            status = "needs_model" if st1 == "error" and cands else st1
            return m, status, round(secs, 3), errs1[:5], {"todo": {"module": m, "errors": errs1, "errors_unchanged": errs0, "edits": ed, "after": text}}, calls, hb
        finally:
            if not accepted:
                write_atomic(dst, before)

    counts, done, total = {}, 0, len(pending)
    total_lean_calls, total_kernel_wall_s, total_heartbeats = 0, 0.0, 0
    last = time.time()
    tracker.start(detail=f"jobs={a.j} persistent_workers={a.persistent_workers}")
    try:
        with cf.ThreadPoolExecutor(a.j) as ex:
            running = set()
            while ready or running:
                while ready and len(running) < a.j:
                    running.add(ex.submit(build, heapq.heappop(ready)[1]))
                fin, running = cf.wait(running, return_when=cf.FIRST_COMPLETED)
                for f in fin:
                    m, st, secs, errs, extra, calls, hb = f.result()
                    total_lean_calls += calls
                    total_kernel_wall_s += secs
                    total_heartbeats += hb
                    if extra and "pair" in extra: pairs.write(json.dumps(extra["pair"]) + "\n")
                    if extra and "todo" in extra: todo.write(json.dumps(extra["todo"]) + "\n")
                    done += 1; counts[st] = counts.get(st, 0) + 1
                    blocked_now = 0
                    if st != "cached" or a.log_cached:
                        log.write(json.dumps({
                            "module": m, "status": st, "seconds": secs,
                            "kernel_wall_s": secs, "lean_calls": calls, "heartbeats": hb, "errors": errs,
                        }) + "\n")
                    if st in ("ok", "cached", "unchanged_ok", "ok_cleaned", "unchanged_ok_rules_broke") or st.startswith("fixed_by_"):
                        for r in rdeps[m]:
                            if r in pending:
                                pending[r] -= 1
                                if pending[r] == 0: push(r)
                    else:
                        stack = list(rdeps[m])
                        while stack:
                            r = stack.pop()
                            if state.get(r) == "blocked" or r not in pending: continue
                            state[r] = "blocked"; counts["blocked"] = counts.get("blocked", 0) + 1
                            blocked_now += 1
                            log.write(json.dumps({"module": r, "status": "blocked", "by": m}) + "\n")
                            stack.extend(rdeps[r])
                    summary_str = " ".join(f"{k}={v}" for k, v in sorted(counts.items())) + f" files={files_used()}"
                    tracker.step(1 + blocked_now, item=m, extra=summary_str)
                if time.time() - last > 60:
                    log.flush(); last = time.time()
                    if rules: pairs.flush(); todo.flush()
                    print(f"[{time.time()-t0:.0f}s] {done}/{total} {counts} files={files_used()}", file=sys.stderr, flush=True)
    finally:
        tracker.finish(extra=" ".join(f"{k}={v}" for k, v in sorted(counts.items())) + f" lean_calls={total_lean_calls}")
        if worker_pool is not None:
            worker_pool.close()
    log.close()
    print(json.dumps({
        "modules": len(deps), "seconds": round(time.time() - t0),
        "lean_calls": total_lean_calls, "kernel_wall_s": round(total_kernel_wall_s, 3),
        "heartbeats": total_heartbeats, **counts,
    }))

if __name__ == "__main__":
    main()
