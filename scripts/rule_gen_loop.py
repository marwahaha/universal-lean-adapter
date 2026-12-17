#!/usr/bin/env python3
"""Steps 1-3: Topological batch compilation (v4.33.1 -> v4.34.0), LLM repair,
iterative ruleset synthesis (r_0 -> r_1 -> ... -> r_m), A/B regression gating, and <50MB releases.

  python3 scripts/rule_gen_loop.py --step0-dir out/step0_fp --src CORPUS \\
      --old-ws WS/v4.33.1 --new-ws WS/v4.34.0 --out out/rule_gen \\
      --secrets secrets.json [--init-rules empty] [--batch-base-size 100] [--resume]

Every batch holds files of a single topological level (depth), so a batch never depends on itself;
its size is min(files left in the level, nominal size), and the nominal size doubles every batch.
A file the fixer cannot repair is retried in the next batch of the same level (up to
--max-deferrals). When its level runs out of batches, it gets one more "level retry" batch only if a
newer ruleset was promoted since it failed; otherwise it is final. Deeper levels therefore always see
final statuses for their dependencies.

Per-batch loop state is checkpointed to OUT/loop_state.json; `--resume` continues after the last
completed batch. With --hf-repo, every finished batch is also committed to a Hugging Face dataset
repo (scripts/hf_push.py).
"""
import argparse
import concurrent.futures as cf
import difflib
import gzip
import hashlib
import json
import os
import random
import resource
import shutil
import subprocess
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))

import corpus_source
import failures
import fixer_edits
import fp_step0_graph
import hf_push
import lean_stage
import lean_worker_pool
import llm_api
import pack_topo_tarballs
import rule_engine
import squashfs_reader
from progress import ProgressTracker, log_line
from reward import forbidden_counts, headers


def _max_rss_kb() -> int:
    # ru_maxrss is bytes on macOS and KiB on Linux.
    val = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    child = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    raw = max(val, child)
    return raw // 1024 if sys.platform == "darwin" else raw


def _emit_olean(lean_bin: str, env: dict, root: Path, rel_path: str, build_dir: Path,
                timeout: float) -> tuple[bool, float, int]:
    """Compile a single passing .lean file to emit its .olean/.ilean into build_dir."""
    src_file = root / rel_path
    stem = rel_path[:-5]
    out_olean = build_dir / (stem + ".olean")
    out_olean.parent.mkdir(parents=True, exist_ok=True)
    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            [lean_bin, f"--root={root}", "--json", "-o", str(out_olean), str(src_file)],
            env=env, capture_output=True, text=True, timeout=timeout,
        )
        return proc.returncode == 0 and out_olean.is_file(), round(time.monotonic() - t0, 3), 1
    except subprocess.TimeoutExpired:
        return False, round(time.monotonic() - t0, 3), 1


def _repair_diff(before: str, after: str, limit: int = 3000) -> str:
    """Unified diff of a verified repair (what changed, with 2 lines of context), capped at `limit` chars."""
    d = "".join(difflib.unified_diff(before.splitlines(keepends=True), after.splitlines(keepends=True),
                                     "before.lean", "after.lean", n=2))
    return d if len(d) <= limit else d[:limit] + "\n... (diff truncated)"


def _build_rulegen_messages(from_v: str, to_v: str, batch_idx: int,
                            prev_summary: dict, repairs: list[dict],
                            unresolved: list[dict]) -> list[dict]:
    repair_samples = []
    for r in repairs[:15]:
        repair_samples.append({
            "module": r["module"],
            "errors_before": [str(e)[:400] for e in r["errors_before"][:6]],
            "diff": r["diff"] if "diff" in r else _repair_diff(r["before"], r["after"]),
        })
    unresolved_samples = [
        {"module": u["module"], "errors": u["errors"][:6]}
        for u in unresolved[:15]
    ]
    schema_doc = (
        "Return a single JSON object with any subset of these keys:\n"
        '- "renames": [{"old": "Old.Const", "new": "New.Const", "kind": "removed_alias"}]\n'
        '- "modules": [{"old": "Mathlib.Old.Mod", "new": "Mathlib.New.Mod"}]\n'
        '- "arg_rules": [{"old": "Fn", "kind": "drop_arg"|"prepend_args"|"permute"|"app1"|"swap2", ...}]\n'
        '- "custom_rules": [{"id": "short_name", "kind": "regex"|"error_regex", '
        '"error_pattern": "regex on error (if error_regex)", "pattern": "python regex on code", '
        '"replacement": "replacement string", "note": "why"}]\n'
        '- "custom_fixers_py": optional Python module string defining `apply_fixers(src: str, errors: list[str]) -> tuple[str, list[dict]]`\n'
        "Only propose generalizable, non-file-specific rules that will NOT break unrelated Lean files."
    )
    return [
        {
            "role": "system",
            "content": (
                f"You synthesize generalizable deterministic Lean {from_v} -> {to_v} migration rulesets "
                "from verified repair diffs and compiler diagnostics. Return valid JSON only."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Batch {batch_idx} summary.\n"
                f"Previous ruleset summary: {json.dumps(prev_summary)}\n\n"
                f"{schema_doc}\n\n"
                f"Verified LLM repairs as unified diffs ({len(repairs)} total, showing {len(repair_samples)}):\n"
                f"{json.dumps(repair_samples, ensure_ascii=False)}\n\n"
                f"Remaining unresolved failures ({len(unresolved)} total, showing {len(unresolved_samples)}):\n"
                f"{json.dumps(unresolved_samples, ensure_ascii=False)}"
            ),
        },
    ]



def _rulegen_feedback(ab: dict) -> str:
    """Tell the rule-gen LLM why its last proposal was not promoted."""
    lines = [
        f"That ruleset was NOT accepted ({ab['decision']}). On the {ab['samples']} test files it resolved "
        f"{ab['resolved_after']} vs {ab['resolved_before']} for the current ruleset; a ruleset is accepted only "
        "if it resolves strictly more (breaking a few previously passing files is fine if the total goes up).",
    ]
    if ab.get("newly_broken"):
        lines.append(f"Files it broke: {ab['newly_broken'][:15]}")
    if ab.get("newly_resolved"):
        lines.append(f"Files it fixed: {ab['newly_resolved'][:15]}")
    invalid = [r for r in ab.get("rejected", []) if str(r.get("reason", "")).startswith("invalid")]
    if invalid:
        lines.append(f"Rules that could not be built: {json.dumps(invalid[:10], ensure_ascii=False)[:2000]}")
    lines.append("Propose a revised ruleset as a single JSON object (same schema).")
    return "\n".join(lines)

# Only these graph.jsonl fields are used here; the rest (mathlib_imports, ...) is dropped on load.
_GRAPH_KEEP = ("module", "path", "kind", "depth", "topo_rank", "in_degree", "deps", "mathlib_imports")


def load_graph_ordered(step0_dir: Path) -> tuple[list[dict], dict[str, dict]]:
    """Stream graph.jsonl (millions of rows) keeping only the fields the loop needs.

    Module names are interned so each `deps` entry is a reference to the one shared string
    rather than its own copy: with ~35M edges that is the difference between ~0.3 GB and ~4 GB.
    """
    intern = sys.intern
    rows = []
    by_mod = {}
    with (step0_dir / "graph.jsonl").open(encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            full = json.loads(line)
            r = {k: full[k] for k in _GRAPH_KEEP if k in full}
            r["module"] = intern(r["module"])
            for k in ("deps", "mathlib_imports"):
                if k in r:
                    r[k] = tuple(intern(d) for d in r[k])
            rows.append(r)
            by_mod[r["module"]] = r
    rows.sort(key=lambda r: r["topo_rank"])
    return rows, by_mod


def make_doubling_batches(rows: list[dict], base_size: int, max_batch_size: int | None = None,
                          max_batches: int | None = None) -> list[list[dict]]:
    """Single-level doubling batches (same schedule as Step 0's batches/ files)."""
    batches = fp_step0_graph.doubling_batches(rows, base_size, max_batch_size=max_batch_size,
                                              level_of=lambda r: int(r.get("depth", 0)))
    return batches[:max_batches] if max_batches is not None else batches


def run_loop(args, *, fixer_client=None, rulegen_client=None,
             old_pool=None, new_pool=None, emit_fn=None, sqsh_archive=None, hf_api=None) -> dict:
    t_loop = time.monotonic()
    out_dir: Path = args.out.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    formalpedia = _check_formalpedia_commit(args)
    # Connect to the Hub first so a missing login / library fails before any compute.
    publisher = None
    if getattr(args, "hf_repo", None):
        if not getattr(args, "resume", False):
            # Fresh run: r_000 and b_001.. are rebuilt, so forget what an earlier run in this dir pushed.
            (out_dir / hf_push.STATE_FILE).unlink(missing_ok=True)
        publisher = hf_push.HFPublisher(
            args.hf_repo, out_dir, private=getattr(args, "hf_private", False),
            from_v=args.from_v, to_v=args.to_v, api=hf_api,
        )
        publisher.start(backfill=bool(getattr(args, "resume", False)))
    src_arg: Path = args.src.resolve()
    use_sqsh = sqsh_archive is not None or squashfs_reader.is_squashfs_path(src_arg)
    own_sqsh = False
    if use_sqsh and sqsh_archive is None:
        sqsh_archive = squashfs_reader.SquashFSArchive(src_arg, prefix=getattr(args, "sqsh_prefix", ""))
        own_sqsh = True
    elif not use_sqsh:
        src_arg = squashfs_reader.resolve_corpus_dir(src_arg)

    mig_src = out_dir / "migrated_src"
    build_old = out_dir / "build_old"
    build_new = out_dir / "build_new"
    rulesets_dir = out_dir / "rulesets"
    releases_dir = out_dir / "releases"
    batches_dir = out_dir / "batches"
    staging_root = out_dir / "batch_src_staging"
    for d in (mig_src, build_old, build_new, rulesets_dir, releases_dir, batches_dir):
        d.mkdir(parents=True, exist_ok=True)

    rows, by_mod = load_graph_ordered(args.step0_dir)
    batches = make_doubling_batches(
        rows, args.batch_base_size,
        max_batch_size=args.max_batch_size, max_batches=args.max_batches,
    )

    # --no-llm: a pass that publishes what compiles unchanged or after the rules, and records every file
    # still broken in OUT/broken.jsonl (input of scripts/rule_lab.py); no fixer, no rule synthesis.
    use_llm = getattr(args, "llm", True)
    if use_llm and fixer_client is None:
        fixer_client = llm_api.LLMClient(llm_api.load_endpoint(args.secrets, args.fixer_profile))
    if use_llm and rulegen_client is None:
        rulegen_client = llm_api.LLMClient(llm_api.load_endpoint(args.secrets, args.rulegen_profile))

    own_pools = old_pool is None or new_pool is None
    if own_pools:
        old_lean, old_env = lean_worker_pool.resolve_lean_env(args.old_ws, str(build_old))
        new_lean, new_env = lean_worker_pool.resolve_lean_env(args.new_ws, str(build_new))
        if getattr(args, "stage_dir", None):
            # Node-local copies of the toolchains and Mathlib (& co.): imports read local disk, not $SCRATCH.
            # Both versions at once (copying is I/O-bound; the two trees are independent).
            with cf.ThreadPoolExecutor(max_workers=2) as ex:
                f_old = ex.submit(lean_stage.stage_env, old_lean, old_env, Path(args.stage_dir),
                                  keep=[str(build_old)], cwd=args.old_ws)
                f_new = ex.submit(lean_stage.stage_env, new_lean, new_env, Path(args.stage_dir),
                                  keep=[str(build_new)], cwd=args.new_ws)
                (old_lean, old_env), (new_lean, new_env) = f_old.result(), f_new.result()
        pool_kw = {"memory_mb": getattr(args, "worker_memory_mb", 0) or 0,
                   "threads": getattr(args, "worker_threads", 0) or 0}
        if pool_kw["memory_mb"] or pool_kw["threads"]:
            log_line("rule_gen_loop", f"Lean workers: memory cap {pool_kw['memory_mb'] or 'none'} MB, "
                                      f"threads {pool_kw['threads'] or 'default'} (each)")
        if old_pool is None:
            old_pool = lean_worker_pool.LeanWorkerPool(
                args.old_ws, args.persistent_workers, lean_bin=old_lean, env=old_env, **pool_kw,
            )
        if new_pool is None:
            new_pool = lean_worker_pool.LeanWorkerPool(
                args.new_ws, args.persistent_workers, lean_bin=new_lean, env=new_env, **pool_kw,
            )
        if pool_kw["memory_mb"]:
            _check_memory_cap(old_pool, new_pool, rows, pool_kw["memory_mb"])
        if emit_fn is None:
            def _default_emit(ver, root, rel_path):
                if ver == "old":
                    return _emit_olean(old_lean, old_env, root, rel_path, build_old, args.timeout)
                return _emit_olean(new_lean, new_env, root, rel_path, build_new, args.timeout)
            emit_fn = _default_emit
    elif emit_fn is None:
        def emit_fn(ver, root, rel_path):
            return True, 0.0, 0

    r0_dir = rulesets_dir / "r_000"
    state_path = out_dir / "loop_state.json"
    batch_params = {"batch_base_size": args.batch_base_size, "max_batch_size": args.max_batch_size,
                    "num_batches": len(batches)}

    old_status: dict[str, str] = {}
    new_status: dict[str, str] = {}
    defer_counts: dict[str, int] = {}
    deferred_queue: list[dict] = []
    # [{"module", "path", "kind": unchanged|rules|llm, "errors"}] from b_1..b_{i-1} for regression tests.
    # Sources are loaded lazily at sampling time (original text, or the verified LLM fix for kind=llm).
    passing_history: list[dict] = []
    watched_version = None    # VERSION of the --watch-ruleset dir adopted last
    # Re-check pass (--no-llm): needs_fix / blocked files queued by level after the ruleset changed.
    last_recheck_ruleset = 0                 # ruleset index of the last re-check (r_000: nothing to redo)
    last_recheck_batch = 0                   # batch number at which it started
    recheck_pending: dict[str, list[str]] = {}   # depth -> modules not yet queued
    recheck_queue: list[list[str]] = []      # batches of modules of the current re-check depth
    recheck_index = None                     # BrokenIndex of OUT/broken.jsonl while a re-check runs
    # Manual fixes (scripts/accept_manual_fix.py): OUT/manual_fixes.jsonl is read from manual_offset on
    # between batches; each new entry queues a re-check of its file, which then tries the fix first.
    manual_offset = 0
    manual_requested: set[str] = set()       # modules whose fix has not been tried yet
    rdeps = None                             # module -> importers (built on the first manual fix)
    # Files the current ruleset failed on (repaired by the LLM, or still broken), carried across batches
    # until there are --min-rulegen-unresolved of them; then Step 3 synthesizes a ruleset from all of them.
    rulegen_pending: dict[str, list] = {"repairs": [], "unresolved": []}
    all_batch_summaries = []
    completed = 0          # batches executed (regular + level retries) -> b_<n> numbering
    plan_idx = 0           # next regular batch in `batches`
    current_ruleset_idx = 0
    replanned = False      # `batches` holds only the files left at a resume with other batch sizes

    if getattr(args, "resume", False) and state_path.is_file():
        st = json.loads(state_path.read_text(encoding="utf-8"))
        replan = st.get("replanned") or st.get("batch_params") != batch_params
        was = st.get("formalpedia_commit")
        if was and formalpedia and was != formalpedia["commit"]:
            raise ValueError(f"--resume: the run used Formalpedia {was[:12]}, this snapshot is "
                             f"{formalpedia['commit'][:12]}; start a new --out instead")
        completed = int(st["completed_batches"])
        plan_idx = int(st.get("plan_idx", completed))
        if replan:
            # Other batch sizes than the saved plan (or a plan re-made at an earlier resume): plan the
            # files not processed yet afresh, in the same order. State is saved after whole batches only,
            # so every file of a finished batch has a status.
            done = set(st["new_status"]) | {r["module"] for r in st.get("deferred_queue") or []}
            remaining = [r for r in rows if r["module"] not in done]
            batches = make_doubling_batches(remaining, args.batch_base_size,
                                            max_batch_size=args.max_batch_size, max_batches=args.max_batches)
            plan_idx, replanned = 0, True
            log_line("rule_gen_loop", f"--resume with batch sizes {args.batch_base_size}/{args.max_batch_size}: "
                     f"{len(remaining):,} unprocessed file(s) re-planned into {len(batches):,} batch(es)")
        current_ruleset_idx = int(st["current_ruleset_idx"])
        old_status, new_status = st["old_status"], st["new_status"]
        defer_counts, deferred_queue = st["defer_counts"], st["deferred_queue"]
        passing_history = st["passing_history"]
        rulegen_pending = st.get("rulegen_pending") or rulegen_pending
        watched_version = st.get("watched_version")
        last_recheck_ruleset = int(st.get("last_recheck_ruleset", 0))
        last_recheck_batch = int(st.get("last_recheck_batch", 0))
        recheck_pending = st.get("recheck_pending") or {}
        recheck_queue = st.get("recheck_queue") or []
        manual_offset = int(st.get("manual_offset", 0))
        manual_requested = set(st.get("manual_requested") or [])
        if recheck_pending or recheck_queue:
            recheck_index = BrokenIndex(out_dir / "broken.jsonl")
        for i in range(1, completed + 1):
            bs = batches_dir / f"b_{i:03d}" / "batch_summary.json"
            if bs.is_file():
                all_batch_summaries.append(json.loads(bs.read_text(encoding="utf-8")))
        log_line("rule_gen_loop", f"resuming after batch b_{completed:03d} with r_{current_ruleset_idx:03d}")
    elif getattr(args, "resume", False) and r0_dir.is_dir():
        log_line("rule_gen_loop", f"--resume: no {state_path.name}; starting at b_001 with existing r_000")
    else:
        # Leftovers of an earlier run in this OUT (the rule lab, if any, waits for the new r_000).
        shutil.rmtree(out_dir / "lab", ignore_errors=True)
        (out_dir / GRAPH_STATUS).unlink(missing_ok=True)
        (out_dir / "broken.jsonl").unlink(missing_ok=True)
        # Manual fixes (OUT/manual_fixes*) are people's work: kept, and queued again from offset 0.
        shutil.rmtree(out_dir / failures.FAILURES, ignore_errors=True)
        rule_engine.init_ruleset(r0_dir, mode=args.init_rules, from_v=args.from_v, to_v=args.to_v)
    adopt = getattr(args, "adopt_ruleset", None)
    if adopt:
        # Switch to a ruleset made elsewhere (e.g. scripts/rule_lab.py) for every batch from here on.
        current_ruleset_idx += 1
        dst = rulesets_dir / f"r_{current_ruleset_idx:03d}"
        shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(Path(adopt), dst, ignore=shutil.ignore_patterns("__pycache__"))
        log_line("rule_gen_loop", f"adopted ruleset {adopt} as r_{current_ruleset_idx:03d}")
    current_ruleset = rulesets_dir / f"r_{current_ruleset_idx:03d}"
    if not current_ruleset.is_dir():
        raise FileNotFoundError(f"ruleset {current_ruleset} missing")
    rng = random.Random(args.seed + completed)

    def _read_orig(rel: str) -> str:
        if use_sqsh:
            return sqsh_archive.read_text(rel)
        return (src_arg / rel).read_text(encoding="utf-8")

    def _read_originals(rels: list[str]) -> dict[str, str]:
        """Original sources for OUT/failures/src (unreadable ones are left out)."""
        out = {}
        for rel in rels:
            try:
                out[rel] = _read_orig(rel)
            except Exception:
                continue
        return out

    def _file_url(rel: str) -> str | None:
        if not (formalpedia or {}).get("commit"):
            return None
        return corpus_source.tree_url(formalpedia).replace("/tree/", "/blob/", 1) + "/" + rel

    manual_entries: dict[str, dict] = {}     # module -> latest queue entry (sha1 of the accepted text, approval)
    for e in failures.read_manual_queue(out_dir)[0]:
        manual_entries[e.get("module")] = e

    def _manual_text(mod: str, rel: str) -> str | None:
        """The submitted fix of `mod`, if its file still has the text that was accepted into the queue."""
        e = manual_entries.get(mod)
        p = out_dir / failures.MANUAL_DIR / rel
        if not e or not p.is_file():
            return None
        text = p.read_text(encoding="utf-8")
        return text if failures.sha1(text) == e.get("sha1") else None

    # --old-check lazy: a file is checked under from_v only when it fails under to_v (to tell "the
    # upgrade broke it" from "it was already broken"). Its dependencies may then lack from_v .oleans
    # (they passed to_v unchanged and were never compiled under from_v): build those on demand,
    # dependencies first, once each (a per-module lock keeps two threads from building the same one).
    old_locks: dict[str, threading.Lock] = {}
    old_locks_guard = threading.Lock()
    old_on_demand = [0]

    def _build_old_one(m: str) -> None:
        with old_locks_guard:
            lk = old_locks.setdefault(m, threading.Lock())
        with lk:
            if old_status.get(m) is not None:
                return
            row = by_mod.get(m)
            status = "blocked"
            if row is not None and all(old_status.get(d) == "ok" for d in row.get("deps", ())):
                try:
                    text = _read_orig(row["path"])
                except (OSError, KeyError, subprocess.SubprocessError):
                    text = ""
                if text:
                    olean = build_old / (row["path"][:-len(".lean")] + ".olean")
                    d = old_pool.check_detailed(m, text, timeout=args.timeout, olean=str(olean))
                    if not d["ok"]:
                        status = "error"
                    elif "olean_written" in d:
                        status = "ok" if d["olean_written"] else "olean_emit_failed"
                    else:   # pools that cannot write .oleans (test fakes): separate emit
                        root = src_arg
                        if use_sqsh:
                            root = staging_root / "old_on_demand"
                            (root / row["path"]).parent.mkdir(parents=True, exist_ok=True)
                            (root / row["path"]).write_text(text, encoding="utf-8")
                        status = "ok" if emit_fn("old", root, row["path"])[0] else "olean_emit_failed"
                    old_on_demand[0] += 1
            old_status[m] = status

    def _ensure_old(m: str) -> bool:
        """True when `m` has a usable from_v .olean, building it (and missing ancestors) if needed."""
        if old_status.get(m) is not None:
            return old_status[m] == "ok"
        need, stack, seen = [], [m], {m}
        while stack:                       # iterative: dependency chains can be very deep
            x = stack.pop()
            if old_status.get(x) is not None:
                continue
            need.append(x)
            for d in (by_mod.get(x) or {}).get("deps", ()):
                if d not in seen:
                    seen.add(d)
                    stack.append(d)
        for x in sorted(need, key=lambda x: (by_mod.get(x) or {}).get("topo_rank", -1)):
            _build_old_one(x)
        return old_status.get(m) == "ok"

    def _load_regression_sample(entry: dict) -> dict | None:
        try:
            if entry.get("kind") == "llm":
                src_text = (mig_src / entry["path"]).read_text(encoding="utf-8")
            else:
                src_text = _read_orig(entry["path"])
        except (OSError, KeyError, subprocess.SubprocessError):
            return None
        return {"module": entry["module"], "source": src_text, "errors": entry.get("errors") or []}

    def _save_state(n_done: int):
        tmp = state_path.with_suffix(".json.partial")
        tmp.write_text(json.dumps({
            "batch_params": batch_params,
            "completed_batches": n_done,
            "plan_idx": plan_idx,
            "replanned": replanned,
            "current_ruleset_idx": current_ruleset_idx,
            "old_status": old_status,
            "new_status": new_status,
            "defer_counts": defer_counts,
            "deferred_queue": deferred_queue,
            "passing_history": passing_history,
            "rulegen_pending": rulegen_pending,
            "watched_version": watched_version,
            "last_recheck_ruleset": last_recheck_ruleset,
            "last_recheck_batch": last_recheck_batch,
            "recheck_pending": recheck_pending,
            "recheck_queue": recheck_queue,
            "manual_offset": manual_offset,
            "manual_requested": sorted(manual_requested),
            "formalpedia_commit": (formalpedia or {}).get("commit"),
        }) + "\n", encoding="utf-8")
        tmp.replace(state_path)

    def _level(rows: list[dict]) -> int | None:
        return int(rows[0].get("depth", 0)) if rows else None

    b_idx = completed
    hf_status = None
    try:
        # Each batch is one level. Deferred files (all from the level just processed) are retried in
        # the next batch of the same level; when that level has no batches left they get a "level
        # retry" batch (only kept when a newer ruleset exists, see the end of the batch body).
        # defer_counts are capped by --max-deferrals, so retries terminate.
        while True:
            new_entries, manual_offset = failures.read_manual_queue(out_dir, manual_offset)
            for e in new_entries:
                m = e.get("module")
                manual_entries[m] = e
                if m in by_mod and new_status.get(m) not in (None, "ok"):
                    manual_requested.add(m)
                    pend = recheck_pending.setdefault(str(by_mod[m].get("depth", 0)), [])
                    if m not in pend:
                        pend.append(m)
                    if recheck_index is None:
                        recheck_index = BrokenIndex(out_dir / "broken.jsonl")
                    log_line("rule_gen_loop", f"manual fix queued for {m}")
            new_version = _watched_ruleset(getattr(args, "watch_ruleset", None), watched_version, rulesets_dir,
                                           current_ruleset_idx + 1)
            if new_version:
                watched_version = new_version
                current_ruleset_idx += 1
                current_ruleset = rulesets_dir / f"r_{current_ruleset_idx:03d}"
                log_line("rule_gen_loop", f"picked up {new_version} from {args.watch_ruleset} as "
                                          f"r_{current_ruleset_idx:03d}")
            # Re-check (--no-llm): once the ruleset changed, at the next level boundary, the end, or after
            # --recheck-every batches, go back over the needs_fix / blocked files level by level before
            # streaming on. Safe between any two batches: no file depends on one of its own level.
            if (not use_llm and getattr(args, "recheck", True) and not deferred_queue and not recheck_queue
                    and not recheck_pending and current_ruleset_idx > last_recheck_ruleset
                    and (plan_idx >= len(batches)
                         or (plan_idx > 0 and _level(batches[plan_idx]) != _level(batches[plan_idx - 1]))
                         or b_idx - last_recheck_batch >= max(1, getattr(args, "recheck_every", 10)))):
                last_recheck_ruleset, last_recheck_batch = current_ruleset_idx, b_idx
                cand: dict[str, list[str]] = defaultdict(list)
                for m, st_m in new_status.items():
                    if st_m in RECHECK_STATUSES and m in by_mod:
                        cand[str(by_mod[m].get("depth", 0))].append(m)
                if cand:
                    recheck_pending = dict(cand)
                    recheck_index = BrokenIndex(out_dir / "broken.jsonl")
                    log_line("rule_gen_loop", f"re-check with r_{current_ruleset_idx:03d}: "
                             f"{sum(map(len, cand.values()))} needs_fix / blocked file(s) in {len(cand)} level(s)")
            while not recheck_queue and recheck_pending:
                d_key = min(recheck_pending, key=int)
                mods = sorted(recheck_pending.pop(d_key), key=lambda m: by_mod[m].get("topo_rank", 0))
                # blocked files only once every dependency compiles (earlier levels of this re-check included)
                eligible = [m for m in mods if new_status.get(m) == "needs_fix" or (
                    new_status.get(m) == "blocked"
                    and all(new_status.get(x) == "ok" for x in by_mod[m].get("deps", ()))) or (
                    m in manual_requested and new_status.get(m) not in ("ok", "blocked")
                    and all(new_status.get(x) == "ok" for x in by_mod[m].get("deps", ())))]
                size = max(args.batch_base_size, args.max_batch_size or 0)
                recheck_queue = [eligible[i:i + size] for i in range(0, len(eligible), size)]
            if recheck_index is not None and not recheck_queue and not recheck_pending:
                recheck_index = None
            is_recheck = bool(recheck_queue) and not deferred_queue
            if not (is_recheck or plan_idx < len(batches) or deferred_queue):
                break
            next_level = _level(batches[plan_idx]) if plan_idx < len(batches) else None
            is_retry = not is_recheck and bool(deferred_queue) and next_level != _level(deferred_queue)
            if is_recheck:
                batch_rows = [by_mod[m] for m in recheck_queue.pop(0)]
            elif is_retry:
                batch_rows = []
            else:
                batch_rows = batches[plan_idx]
                plan_idx += 1
            b_idx += 1
            b_tag = f"b_{b_idx:03d}"
            b_out = batches_dir / b_tag
            b_out.mkdir(parents=True, exist_ok=True)
            b_level = _level(deferred_queue) if is_retry else _level(batch_rows)
            log_line("rule_gen_loop", f"=== Batch {b_tag} level {b_level} "
                     f"({len(batch_rows)} {'re-checked' if is_recheck else 'new'} + {len(deferred_queue)} retried"
                     f"{', level retry' if is_retry else ''}) "
                     f"using ruleset r_{current_ruleset_idx:03d} ===")

            # Merge any deferred items from previous batch ahead of batch_rows (keeping topo order).
            seen_b = set()
            work_items = []
            for item in [*deferred_queue, *batch_rows]:
                if item["module"] not in seen_b:
                    seen_b.add(item["module"])
                    work_items.append(item)
            deferred_queue = []

            batch_src_dir = src_arg
            batch_stage_dir = None
            if use_sqsh:
                batch_stage_dir = staging_root / b_tag
                shutil.rmtree(batch_stage_dir, ignore_errors=True)
                log_line("rule_gen_loop", f"[{b_tag}] selectively extracting {len(work_items)} files from {src_arg.name}")
                sqsh_archive.extract_subset([r["path"] for r in work_items], batch_stage_dir)
                batch_src_dir = batch_stage_dir

            on_demand_before = old_on_demand[0]
            mem_before = _pool_memory_stats(old_pool, new_pool)
            tracker = ProgressTracker(f"step1_2:{b_tag}", total=len(work_items), interval_s=15.0, heartbeat_s=30.0)
            tracker.start(detail=f"ruleset r_{current_ruleset_idx:03d}, {getattr(args, 'jobs', 1)} parallel jobs")

            batch_logs = []
            llm_records = []      # full fixer / rule-gen exchanges -> b_<n>/llm_logs.jsonl.gz
            broken_records = []   # --no-llm: files the rules did not fix -> OUT/broken.jsonl
            repairs_for_rulegen = []
            unresolved_for_rulegen = []
            next_deferred = []
            needed_llm = False
            state_lock = threading.Lock()
            b_stats = {
                "batch": b_tag,
                "ruleset_used": f"r_{current_ruleset_idx:03d}",
                "formalpedia_commit": (formalpedia or {}).get("commit"),
                "total": len(work_items),
                "old_ok": 0,
                "old_failed": 0,
                "old_skipped": 0,       # passed to_v unchanged: from_v check not needed (--old-check lazy)
                "old_on_demand": 0,     # from_v .oleans built for dependencies of files that needed one
                "unchanged_ok": 0,
                "fixed_by_rules": 0,
                "fixed_by_llm": 0,
                "fixed_by_human": 0,
                "deferred": 0,
                "blocked": 0,
                "failed": 0,
                "needs_fix": 0,         # --no-llm: still broken after the rules (recorded in broken.jsonl)
                "llm_errors": 0,
                "olean_emit_failed": 0,
                "timeouts": 0,          # checks killed after --timeout (either version)
                "worker_failures": 0,   # Lean worker crashed / exited (e.g. out of memory)
                "memory_limits": 0,     # hit the per-worker memory cap (--worker-memory-mb)
                "level": b_level,
                "level_retry": is_retry,
                "recheck": is_recheck,
                "recheck_skipped": 0,   # re-checked needs_fix files the new rules leave unchanged (no compile)
                "broken_new": 0,
                "lean_calls": 0,
                "kernel_wall_s": 0.0,
                "heartbeats": 0,
                "llm_calls": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "cost_usd": 0.0,
            }

            def _check(pool, mod: str, text: str, olean: Path | None) -> dict:
                # Only pass `olean` when wanted: test fakes accept the plain signature.
                if olean is None:
                    return pool.check_detailed(mod, text, timeout=args.timeout)
                return pool.check_detailed(mod, text, timeout=args.timeout, olean=str(olean))

            def _process_one(row: dict):
                nonlocal needed_llm
                mod, rel = row["module"], row["path"]
                olean_rel = rel[:-len(".lean")] + ".olean"
                with state_lock:
                    prev_new_status = new_status.get(mod)
                tracker.begin_item(mod)
                t_mod = time.monotonic()
                src_file = batch_src_dir / rel
                orig_text = src_file.read_text(encoding="utf-8") if src_file.is_file() else ""

                rec = {
                    "batch": b_tag,
                    "module": mod,
                    "path": rel,
                    "depth": row.get("depth", 0),
                    "topo_rank": row.get("topo_rank", 0),
                    "ruleset": f"r_{current_ruleset_idx:03d}",
                    "lean_calls": 0,
                    "kernel_wall_s": 0.0,
                    "heartbeats": 0,
                    "llm_calls": 0,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                    "cost_usd": 0.0,
                    "rule_edits": [],
                }

                def _finalize(status_str: str, step_extra: str = ""):
                    rec["status"] = status_str
                    rec["kernel_wall_s"] = round(rec["kernel_wall_s"], 3)
                    rec["wall_s"] = round(time.monotonic() - t_mod, 3)
                    rec["max_rss_kb"] = _max_rss_kb()
                    with state_lock:
                        for k in ("lean_calls", "heartbeats", "llm_calls", "prompt_tokens", "completion_tokens", "total_tokens"):
                            b_stats[k] += rec[k]
                        b_stats["kernel_wall_s"] = round(b_stats["kernel_wall_s"] + rec["kernel_wall_s"], 3)
                        b_stats["cost_usd"] = round(b_stats["cost_usd"] + rec["cost_usd"], 8)
                        batch_logs.append(rec)
                    tracker.end_item(mod)
                    tracker.step(1, item=mod, outcome=_OUTCOME_LABELS.get(status_str, status_str.replace("_", " ")))

                if not orig_text:
                    with state_lock:
                        old_status[mod] = "blocked"
                        new_status[mod] = "blocked"
                        b_stats["old_failed"] += 1
                        b_stats["blocked"] += 1
                    rec["blocked_by"] = "missing_file"
                    _finalize("source_blocked")
                    return

                def _olean_ok(d: dict, ver: str, root: Path) -> bool:
                    """The worker wrote the .olean during its check (no second compile); pools that
                    cannot (test fakes) fall back to emit_fn."""
                    if "olean_written" not in d:
                        return _emit(ver, root)
                    if not d["olean_written"]:
                        rec.setdefault("olean_emit_failed", []).append(ver)
                        if d.get("olean_error"):
                            rec.setdefault("olean_errors", []).append(f"{ver}: {d['olean_error']}"[:500])
                    return bool(d["olean_written"])

                def _emit(ver: str, root: Path) -> bool:
                    ok_e, e_s, e_c = emit_fn(ver, root, rel)
                    rec["lean_calls"] += e_c
                    rec["kernel_wall_s"] += e_s
                    if not ok_e:
                        rec.setdefault("olean_emit_failed", []).append(ver)
                    return bool(ok_e)

                def _old_check() -> bool:
                    """Check the original under from_v (dependencies' from_v .oleans built on demand).
                    True if it compiles; otherwise the file is finalized here."""
                    if old_status.get(mod) == "ok":
                        return True              # checked in an earlier batch (re-check / level retry)
                    bad_old_dep = next((d for d in row.get("deps", ()) if not _ensure_old(d)), None)
                    if bad_old_dep:
                        with state_lock:
                            old_status[mod] = "blocked"
                            new_status[mod] = "blocked"
                            b_stats["old_failed"] += 1
                            b_stats["blocked"] += 1
                        rec["blocked_by"] = bad_old_dep
                        _finalize("source_blocked")
                        return False
                    # Only write the from_v .olean if something imports this file.
                    need_old_olean = getattr(args, "emit_all_old_oleans", False) or row.get("in_degree", 1) > 0
                    d_old = _check(old_pool, mod, orig_text, build_old / olean_rel if need_old_olean else None)
                    rec["lean_calls"] += d_old["lean_calls"]
                    rec["kernel_wall_s"] += d_old["kernel_wall_s"]
                    rec["heartbeats"] += d_old["heartbeats"]
                    if not d_old["ok"]:
                        infra = _infra_failure(d_old)
                        st_old = f"source_{infra}" if infra else "source_error"
                        with state_lock:
                            old_status[mod] = "error"
                            new_status[mod] = st_old
                            b_stats["old_failed"] += 1
                            if infra:
                                b_stats[infra + "s"] += 1
                        rec["old_errors"] = d_old["errors"][:5]
                        _finalize(st_old)
                        return False
                    old_emit_ok = _olean_ok(d_old, "old", batch_src_dir) if need_old_olean else True
                    with state_lock:
                        # Without its old .olean, dependents cannot compile under v4.33.1 -> block them.
                        old_status[mod] = "ok" if old_emit_ok else "olean_emit_failed"
                        b_stats["old_ok"] += 1
                        if not old_emit_ok:
                            b_stats["olean_emit_failed"] += 1
                    return True

                eager_old = getattr(args, "old_check", "lazy") == "eager"
                if eager_old and not _old_check():
                    return

                with state_lock:
                    bad_new_dep = next((d for d in row.get("deps", ()) if new_status.get(d) != "ok"), None)

                if bad_new_dep:
                    with state_lock:
                        # Only defer on a dependency that is still pending (deferred); a final failure
                        # (error / blocked / olean_emit_failed / source_error) can never unblock us.
                        dep_pending = new_status.get(bad_new_dep) is None
                        if dep_pending and args.defer_failed and defer_counts.get(mod, 0) < args.max_deferrals:
                            defer_counts[mod] = defer_counts.get(mod, 0) + 1
                            next_deferred.append(row)
                            b_stats["deferred"] += 1
                            st_dep = "deferred_dep"
                        else:
                            new_status[mod] = "blocked"
                            b_stats["blocked"] += 1
                            st_dep = "blocked"
                    rec["blocked_by"] = bad_new_dep
                    _finalize(st_dep)
                    return

                # Step 2a: Probe unchanged or apply ruleset r_{i-1}.
                emit_new = not getattr(args, "skip_new_leaf_oleans", False) or row.get("in_degree", 1) > 0
                new_olean = build_new / olean_rel if emit_new else None
                d_unch = None
                manual_text = _manual_text(mod, rel)
                with state_lock:
                    manual_requested.discard(mod)
                if is_recheck and prev_new_status == "needs_fix" and recheck_index is not None:
                    br = recheck_index.get(mod)
                    if br and br.get("tried"):
                        # Known broken unchanged; recompile only if the current rules (or a manual fix)
                        # change what would be tried.
                        errs0 = br.get("errors_original") or br.get("errors") or []
                        again, _, _ = rule_engine.safe_apply_ruleset(orig_text, current_ruleset, errs0)
                        if _tried_key(again, manual_text) == br["tried"]:
                            rec["recheck"] = "rules_unchanged"
                            with state_lock:
                                b_stats["recheck_skipped"] += 1
                            _finalize("needs_fix")
                            return
                        d_unch = {"ok": False, "errors": errs0, "kernel_wall_s": 0.0, "lean_calls": 0,
                                  "cache_hit": False, "heartbeats": 0}
                if d_unch is None:
                    d_unch = _check(new_pool, mod, orig_text, new_olean)
                rec["lean_calls"] += d_unch["lean_calls"]
                rec["kernel_wall_s"] += d_unch["kernel_wall_s"]
                rec["heartbeats"] += d_unch["heartbeats"]

                dst_mig = mig_src / rel
                dst_mig.parent.mkdir(parents=True, exist_ok=True)

                def _succeed(text: str, status_str: str, hist_kind: str, d_ok: dict, extra=None):
                    dst_mig.write_text(text, encoding="utf-8")
                    emit_ok = _olean_ok(d_ok, "new", mig_src) if emit_new else True
                    with state_lock:
                        # A missing new .olean would break dependents -> not "ok" (they get deferred/blocked).
                        new_status[mod] = "ok" if emit_ok else "olean_emit_failed"
                        b_stats[status_str] += 1
                        if not emit_ok:
                            b_stats["olean_emit_failed"] += 1
                        passing_history.append({"module": mod, "path": rel, "kind": hist_kind,
                                                "errors": [str(e) for e in d_unch["errors"][:10]]})
                        if extra is not None:
                            extra()
                    _finalize(status_str if emit_ok else "olean_emit_failed")

                if d_unch["ok"]:
                    if not eager_old:
                        with state_lock:
                            b_stats["old_skipped"] += 1
                    _succeed(orig_text, "unchanged_ok", "unchanged", d_unch)
                    return
                infra = _infra_failure(d_unch)
                if infra:
                    # Not a breakage the rules or the LLM could fix (there are no Lean errors to show
                    # them), and not part of the hit rate: record it and move on.
                    with state_lock:
                        new_status[mod] = "error"
                        b_stats["failed"] += 1
                        b_stats[infra + "s"] += 1
                    rec["new_errors"] = d_unch["errors"][:5]
                    _finalize(infra)
                    return
                if not eager_old and not _old_check():
                    return                       # the original was already broken (or blocked) under from_v
                with state_lock:
                    b_stats["broken_new"] += 1   # compiles under from_v, breaks unchanged under to_v

                if manual_text is not None:
                    # A fix submitted by a person (scripts/accept_manual_fix.py): same rules as for the
                    # rewrite rules (no sorry & co., no lost declaration, statements unchanged unless a
                    # maintainer approved exactly this text), and no new local imports.
                    base_m = rule_engine.apply_rules.apply(orig_text, rule_engine._rules_for(current_ruleset))[0]
                    probs = rule_engine.rewrite_problems(orig_text, base_m, manual_text, d_unch["errors"])
                    if (probs and manual_entries.get(mod, {}).get("statement_change_approved")
                            and all(p.startswith("changes the statement") for p in probs)):
                        probs = []
                    new_local = failures.local_imports(manual_text) - failures.local_imports(orig_text)
                    if new_local:
                        probs.append("imports new local file(s) " + ", ".join(sorted(new_local)[:3]))
                    if probs:
                        rec["manual_fix"] = {"accepted": False, "reason": "; ".join(probs)}
                    else:
                        d_man = _check(new_pool, mod, manual_text, new_olean)
                        rec["lean_calls"] += d_man["lean_calls"]
                        rec["kernel_wall_s"] += d_man["kernel_wall_s"]
                        rec["heartbeats"] += d_man["heartbeats"]
                        if d_man["ok"]:
                            rec["manual_fix"] = {"accepted": True}
                            _succeed(manual_text, "fixed_by_human", "human", d_man)
                            return
                        rec["manual_fix"] = {"accepted": False, "errors": [str(e) for e in d_man["errors"][:10]]}

                # A rule must never "fix" a file with sorry & co., by deleting/renaming a declaration or by
                # changing a statement: such output is dropped (the standard rename rules' output is kept).
                rewritten, edits, problems = rule_engine.safe_apply_ruleset(
                    orig_text, current_ruleset, d_unch["errors"])
                rules_out = rewritten          # what the rules produce (the re-check compares against this)
                rec["errors_unchanged"] = [str(e) for e in d_unch["errors"][:10]]   # for audit_published.py
                if problems:
                    rec["rules_rejected"] = "; ".join(problems)
                rec["rule_edits"] = edits
                cur_text, cur_errs = orig_text, d_unch["errors"]
                if edits and rewritten != orig_text:
                    d_rules = _check(new_pool, mod, rewritten, new_olean)
                    rec["lean_calls"] += d_rules["lean_calls"]
                    rec["kernel_wall_s"] += d_rules["kernel_wall_s"]
                    rec["heartbeats"] += d_rules["heartbeats"]
                    if d_rules["ok"]:
                        _succeed(rewritten, "fixed_by_rules", "rules", d_rules)
                        return
                    cur_text, cur_errs = rewritten, d_rules["errors"]

                if not use_llm:
                    # Final for this pass: dependents are blocked. A later pass with a better ruleset
                    # (--adopt-ruleset) picks them up again.
                    rec["final_errors"] = [str(e) for e in cur_errs[:5]]
                    with state_lock:
                        new_status[mod] = "needs_fix"
                        b_stats["needs_fix"] += 1
                        broken_records.append({
                            # the re-check skips it until the rules' output (or the manual fix) changes
                            "tried": _tried_key(rules_out, manual_text),
                            "module": mod, "path": rel, "depth": row.get("depth", 0),
                            "deps": list(row.get("deps", ())), "batch": b_tag,
                            "ruleset": f"r_{current_ruleset_idx:03d}",
                            "errors": [str(e) for e in cur_errs[:20]],              # after the rules
                            "errors_original": [str(e) for e in d_unch["errors"][:20]],
                            "old_status": old_status.get(mod),
                        })
                    _finalize("needs_fix")
                    return

                # Step 2b: File is broken under r_{i-1} -> run Fixer LLM with bounded attempts.
                with state_lock:
                    needed_llm = True
                rec["errors_before_llm"] = cur_errs[:10]
                fixed_by_llm = False
                fb = forbidden_counts(orig_text)
                hb_orig = headers(orig_text)
                # r_{i-1} may legitimately rename constants inside statements: accept either form per declaration
                hb_ruled = headers(cur_text)
                attempt_text = cur_text
                attempt_errs = cur_errs
                llm_failed = False
                note = ""      # why the previous reply could not be used (shown in the next prompt)
                for attempt in range(1, args.max_llm_attempts + 1):
                    msgs = fixer_edits.build_messages(mod, attempt_text, attempt_errs, args.from_v, args.to_v,
                                                      attempt, note)
                    try:
                        resp = fixer_client.chat(msgs)
                        if not isinstance(resp, dict) or not isinstance(resp.get("content"), str):
                            raise ValueError(f"malformed LLM response: {type(resp).__name__}")
                    except Exception as exc:  # network / HTTP / context-length failure: record and move on
                        llm_failed = True
                        rec.setdefault("llm_errors", []).append(f"{type(exc).__name__}: {exc}"[:500])
                        with state_lock:
                            b_stats["llm_errors"] += 1
                            llm_records.append({"kind": "fixer", "module": mod, "attempt": attempt,
                                                "ruleset": f"r_{current_ruleset_idx:03d}", "request": msgs,
                                                "error": f"{type(exc).__name__}: {exc}"[:2000]})
                        log_line("rule_gen_loop", f"[{b_tag}] fixer LLM failed on {mod}: {type(exc).__name__}: {exc}"[:300])
                        break
                    rec["llm_calls"] += 1
                    rec["prompt_tokens"] += resp["prompt_tokens"]
                    rec["completion_tokens"] += resp["completion_tokens"]
                    rec["total_tokens"] += resp["total_tokens"]
                    rec["cost_usd"] = round(rec["cost_usd"] + resp["cost_usd"], 8)

                    lrec = {"kind": "fixer", "module": mod, "attempt": attempt,
                            "ruleset": f"r_{current_ruleset_idx:03d}", "request": msgs, "response": resp["content"],
                            **{k: resp.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens",
                                                        "cost_usd", "latency_s", "finish_reason")}}
                    with state_lock:
                        llm_records.append(lrec)

                    # A rejected reply leaves the file as it was; the next prompt says what was wrong.
                    cand, reply_kind, note = fixer_edits.candidate_from_reply(
                        attempt_text, resp["content"], resp.get("finish_reason"),
                        strip_thinking=llm_api.strip_thinking)
                    lrec["reply_kind"] = reply_kind
                    if cand is None:
                        lrec["outcome"] = reply_kind    # truncated / empty_reply / bad_edits / no_edits / unparseable
                        lrec["problem"] = note[:1000]
                        continue
                    fa = forbidden_counts(cand)
                    if any(fa[w] > fb[w] for w in fb):
                        note = "the edits introduced a forbidden construct (sorry/admit/axiom/native_decide)"
                        lrec["outcome"] = "rejected_forbidden"
                        lrec["problem"] = note
                        continue
                    ha = headers(cand)
                    altered = [n for n in hb_orig if ha.get(n) not in (hb_orig[n], hb_ruled.get(n))]
                    if altered:
                        removed = [n for n in altered if n not in ha]
                        changed = [n for n in altered if n in ha]
                        note = "declaration statements must stay exactly as they are (only proofs may change); "
                        note += "; ".join(part for part in (
                            ("these were changed: " + ", ".join(changed[:5])) if changed else "",
                            ("these were removed or renamed: " + ", ".join(removed[:5])) if removed else "",
                        ) if part)
                        lrec["outcome"] = "rejected_header"
                        lrec["problem"] = note[:1000]
                        continue
                    note = ""
                    d_cand = _check(new_pool, mod, cand, new_olean)
                    rec["lean_calls"] += d_cand["lean_calls"]
                    rec["kernel_wall_s"] += d_cand["kernel_wall_s"]
                    rec["heartbeats"] += d_cand["heartbeats"]
                    lrec["outcome"] = "accepted" if d_cand["ok"] else "compile_failed"
                    if not d_cand["ok"]:
                        lrec["errors"] = [str(e) for e in d_cand["errors"][:5]]
                    if d_cand["ok"]:
                        rec["llm_attempt_won"] = attempt
                        fixed_by_llm = True
                        _succeed(cand, "fixed_by_llm", "llm", d_cand, extra=lambda: repairs_for_rulegen.append({
                            "module": mod,
                            # text after r_{i-1} (what the LLM saw) -> verified fix
                            "diff": _repair_diff(cur_text, cand),
                            "errors_before": [str(e) for e in cur_errs[:20]],
                            "original": orig_text,        # pre-r_{i-1} text: A/B samples re-apply rulesets to this
                            "errors_original": [str(e) for e in d_unch["errors"][:20]],
                        }))
                        return
                    attempt_text = cand
                    attempt_errs = d_cand["errors"]

                rec["final_errors"] = attempt_errs[:5]
                with state_lock:
                    unresolved_for_rulegen.append({
                        "module": mod, "errors": [str(e) for e in attempt_errs[:20]],
                        "original": orig_text, "errors_original": [str(e) for e in d_unch["errors"][:20]],
                    })
                    final_fail = "llm_error" if llm_failed else "failed"
                    if args.defer_failed and defer_counts.get(mod, 0) < args.max_deferrals:
                        defer_counts[mod] = defer_counts.get(mod, 0) + 1
                        # Remember the ruleset it failed under: a level retry only helps with a newer one.
                        next_deferred.append({**row, "failed_under": current_ruleset_idx, "fail_status": final_fail})
                        b_stats["deferred"] += 1
                        st_fail = "deferred"
                    else:
                        new_status[mod] = "error"
                        b_stats["failed"] += 1
                        st_fail = final_fail
                _finalize(st_fail)

            # Group batch work_items by topological depth and execute each level concurrently.
            by_depth: dict[int, list[dict]] = defaultdict(list)
            for row in work_items:
                by_depth[int(row.get("depth", 0))].append(row)

            n_jobs = max(1, getattr(args, "jobs", 1))
            try:
                with cf.ThreadPoolExecutor(max_workers=n_jobs) as ex:
                    for depth_key in sorted(by_depth):
                        # Files with the same imports back to back: a worker reuses the environment it
                        # loaded for the previous one instead of importing Mathlib (& co.) again.
                        level_rows = sorted(by_depth[depth_key], key=_import_key)
                        if n_jobs == 1 or len(level_rows) == 1:
                            for row in level_rows:
                                _process_one(row)
                        else:
                            list(ex.map(_process_one, level_rows))
            finally:
                tracker.finish()
                if batch_stage_dir is not None and not getattr(args, "keep_staged_src", False):
                    shutil.rmtree(batch_stage_dir, ignore_errors=True)

            b_stats["old_on_demand"] = old_on_demand[0] - on_demand_before
            mem_after = _pool_memory_stats(old_pool, new_pool)
            for k in mem_after:   # worker restarts near the memory cap / files re-run on a fresh worker
                b_stats[k] = mem_after[k] - mem_before.get(k, 0)
            batch_logs.sort(key=lambda r: (r.get("topo_rank", 0), r["module"]))

            # Step 3: Build ruleset r_i using rule_gen LLM ONLY if r_{i-1} failed on >=1 file in b_i.
            # A proposal is promoted only if it raises the resolution rate of the A/B sample set (it may
            # break some previously passing files); otherwise the LLM is asked again with feedback, up to
            # --max-rulegen-attempts times.
            step3_info = {"ruleset_updated": False, "ruleset_id": f"r_{current_ruleset_idx:03d}", "attempts": 0}
            # Pool this batch's failures of the ruleset with those carried over from earlier batches
            # (one entry per module, newest wins; capped so loop_state.json stays small).
            for key, new_items in (("repairs", repairs_for_rulegen), ("unresolved", unresolved_for_rulegen)):
                fresh = {x["module"] for x in new_items}
                rulegen_pending[key] = ([x for x in rulegen_pending[key] if x["module"] not in fresh]
                                        + new_items)[-RULEGEN_POOL_CAP:]
            repairs_for_rulegen = list(rulegen_pending["repairs"])
            unresolved_for_rulegen = list(rulegen_pending["unresolved"])
            n_pending = len({x["module"] for x in repairs_for_rulegen + unresolved_for_rulegen})
            min_pending = max(1, getattr(args, "min_rulegen_unresolved", 1) or 1)
            level_closing = not (plan_idx < len(batches) and _level(batches[plan_idx]) == b_level)
            # Deferred files only get a level retry under a newer ruleset: don't make them wait for the threshold.
            run_step3 = use_llm and n_pending >= min_pending or (n_pending > 0 and level_closing and bool(next_deferred))
            step3_info["pending_files"] = n_pending
            if n_pending and not run_step3:
                log_line("rule_gen_loop", f"[{b_tag}] Step 3 waits: {n_pending} file(s) the rules did not fix so far, "
                         f"rule synthesis starts at {min_pending} (--min-rulegen-unresolved)")
            if run_step3:
                rulegen_pending = {"repairs": [], "unresolved": []}   # used now, whatever the gate decides
                log_line("rule_gen_loop", f"[{b_tag}] Step 3: synthesizing r_{current_ruleset_idx + 1:03d} "
                         f"(repairs={len(repairs_for_rulegen)}, unresolved={len(unresolved_for_rulegen)})")
                prev_sum = rule_engine.ruleset_summary(current_ruleset)
                rg_msgs = _build_rulegen_messages(
                    args.from_v, args.to_v, b_idx, prev_sum, repairs_for_rulegen, unresolved_for_rulegen,
                )
                cand_ruleset_idx = current_ruleset_idx + 1
                cand_ruleset_dir = rulesets_dir / f"r_{cand_ruleset_idx:03d}"
                # Fixed sample set for every attempt, so resolution rates are comparable.
                reg_entries = rng.sample(
                    passing_history, min(len(passing_history), args.regression_sample_size),
                ) if passing_history else []
                reg_sample = [r for r in map(_load_regression_sample, reg_entries) if r is not None]
                # Failing samples use the ORIGINAL (pre-r_{i-1}) text: ab_filter_rules applies each
                # candidate ruleset to it exactly as a real run would.
                fail_samples = [
                    {"module": rp["module"], "source": rp["original"], "errors": rp["errors_original"]}
                    for rp in repairs_for_rulegen
                ] + [
                    {"module": u["module"], "source": u["original"], "errors": u["errors_original"]}
                    for u in unresolved_for_rulegen[:args.regression_sample_size]
                ]

                def _ab_verify(mod, text):
                    d = new_pool.check_detailed(mod, text, timeout=args.timeout)
                    b_stats["lean_calls"] += d["lean_calls"]
                    b_stats["kernel_wall_s"] = round(b_stats["kernel_wall_s"] + d["kernel_wall_s"], 3)
                    b_stats["heartbeats"] += d["heartbeats"]
                    return d["ok"], d["errors"]

                reports = []
                max_attempts = max(1, getattr(args, "max_rulegen_attempts", 3))
                for rg_attempt in range(1, max_attempts + 1):
                    step3_info["attempts"] = rg_attempt
                    proposal = None
                    rg_rec = {"kind": "rule_gen", "batch": b_tag, "attempt": rg_attempt,
                              "ruleset": f"r_{current_ruleset_idx:03d}", "request": rg_msgs}
                    llm_records.append(rg_rec)
                    try:
                        rg_resp = rulegen_client.chat(rg_msgs)
                        if not isinstance(rg_resp, dict) or not isinstance(rg_resp.get("content"), str):
                            raise ValueError(f"malformed LLM response: {type(rg_resp).__name__}")
                        rg_rec["response"] = rg_resp["content"]
                        rg_rec.update({k: rg_resp.get(k) for k in ("prompt_tokens", "completion_tokens",
                                                                    "total_tokens", "cost_usd", "latency_s",
                                                                    "finish_reason")})
                        if rg_resp.get("finish_reason") == "length":
                            log_line("rule_gen_loop", f"[{b_tag}] rule-gen attempt {rg_attempt}: reply cut off at "
                                     f"max_tokens ({rg_resp['completion_tokens']} tokens); raise max_tokens "
                                     "of the rule_gen profile if this repeats")
                        b_stats["llm_calls"] += 1
                        b_stats["prompt_tokens"] += rg_resp["prompt_tokens"]
                        b_stats["completion_tokens"] += rg_resp["completion_tokens"]
                        b_stats["total_tokens"] += rg_resp["total_tokens"]
                        b_stats["cost_usd"] = round(b_stats["cost_usd"] + rg_resp["cost_usd"], 8)
                        proposal = llm_api.extract_json_payload(rg_resp["content"])
                    except Exception as exc:  # LLM failure or unparseable JSON
                        step3_info["error"] = f"rule_gen: {type(exc).__name__}: {exc}"[:500]
                        rg_rec["error"] = step3_info["error"]
                        log_line("rule_gen_loop", f"[{b_tag}] rule-gen attempt {rg_attempt} failed: {step3_info['error']}")
                        if isinstance(exc, llm_api.LLMError) and not getattr(exc, "retryable", True):
                            break     # e.g. context too long: asking again won't help
                        continue
                    if not isinstance(proposal, dict):
                        step3_info["error"] = "rule_gen: proposal is not a JSON object"
                        rg_rec["error"] = step3_info["error"]
                        continue

                    try:
                        ab = rule_engine.ab_filter_rules(
                            current_ruleset, cand_ruleset_dir, proposal,
                            verify_fn=_ab_verify, failing_samples=fail_samples, regression_samples=reg_sample,
                        )
                    except Exception as exc:
                        step3_info["error"] = f"ab_filter: {type(exc).__name__}: {exc}"[:500]
                        rg_rec["error"] = step3_info["error"]
                        log_line("rule_gen_loop", f"[{b_tag}] A/B gate failed: {step3_info['error']}")
                        shutil.rmtree(cand_ruleset_dir, ignore_errors=True)
                        break
                    ab["attempt"] = rg_attempt
                    reports.append(ab)
                    rg_rec["gate"] = {k: ab[k] for k in ("decision", "resolution_before", "resolution_after",
                                                          "newly_resolved", "newly_broken")}
                    if ab.get("prev_ruleset_breaks_passing"):
                        step3_info["prev_ruleset_breaks_passing"] = ab["prev_ruleset_breaks_passing"]
                    if ab["decision"] == "accepted" and sum(ab["added"].values()) > 0:
                        current_ruleset = cand_ruleset_dir
                        current_ruleset_idx = cand_ruleset_idx
                        step3_info.update({
                            "ruleset_updated": True,
                            "ruleset_id": f"r_{current_ruleset_idx:03d}",
                            "added": ab["added"],
                            "resolution_before": ab["resolution_before"],
                            "resolution_after": ab["resolution_after"],
                            "newly_broken": len(ab["newly_broken"]),
                            "regression_tested": len(reg_sample),
                        })
                        step3_info.pop("error", None)
                        log_line("rule_gen_loop", f"[{b_tag}] promoted {step3_info['ruleset_id']} on attempt "
                                 f"{rg_attempt}: resolution {ab['resolved_before']}/{ab['samples']} -> "
                                 f"{ab['resolved_after']}/{ab['samples']} (newly broken: {len(ab['newly_broken'])})")
                        break
                    shutil.rmtree(cand_ruleset_dir, ignore_errors=True)
                    log_line("rule_gen_loop", f"[{b_tag}] attempt {rg_attempt} rejected ({ab['decision']}): "
                             f"resolution {ab['resolved_before']}/{ab['samples']} -> "
                             f"{ab['resolved_after']}/{ab['samples']}")
                    # Ask again, telling the LLM what its last proposal did.
                    rg_msgs = rg_msgs + [
                        {"role": "assistant", "content": rg_resp["content"]},
                        {"role": "user", "content": _rulegen_feedback(ab)},
                    ]
                if reports:
                    (b_out / "promotion_report.json").write_text(
                        json.dumps({"attempts": reports}, indent=2) + "\n", encoding="utf-8")
                if not step3_info["ruleset_updated"]:
                    log_line("rule_gen_loop", f"[{b_tag}] no ruleset raised resolution after "
                             f"{step3_info['attempts']} attempt(s); keeping r_{current_ruleset_idx:03d}")
            elif not n_pending:
                log_line("rule_gen_loop", f"[{b_tag}] r_{current_ruleset_idx:03d} handled all eligible files; skipping rule synthesis")

            # Deferred files: keep them for the next batch of this level, or for a level retry batch if a
            # newer ruleset now exists than the one they failed under; otherwise their failure is final.
            next_same_level = plan_idx < len(batches) and _level(batches[plan_idx]) == b_level
            rec_by_mod = {r["module"]: r for r in batch_logs}
            deferred_queue = []
            for item in next_deferred:
                if next_same_level or current_ruleset_idx > int(item.get("failed_under", current_ruleset_idx)):
                    deferred_queue.append(item)
                    continue
                mod = item["module"]
                new_status[mod] = "error"
                b_stats["deferred"] -= 1
                b_stats["failed"] += 1
                rec = rec_by_mod.get(mod)
                if rec is not None:
                    rec["status"] = item.get("fail_status", "failed")
                    rec["final_reason"] = "level_closed_without_newer_ruleset"
            if deferred_queue and not next_same_level:
                log_line("rule_gen_loop", f"[{b_tag}] level {b_level} done; {len(deferred_queue)} file(s) get a "
                         f"level retry with r_{current_ruleset_idx:03d}")

            with (b_out / "step2_logs.jsonl").open("w", encoding="utf-8") as lfh:
                for r in batch_logs:
                    lfh.write(json.dumps(r, ensure_ascii=False) + "\n")
            if broken_records:
                with (out_dir / "broken.jsonl").open("a", encoding="utf-8") as bfh:
                    for r in broken_records:
                        bfh.write(json.dumps(r, ensure_ascii=False) + "\n")
            with gzip.open(b_out / "llm_logs.jsonl.gz", "wt", encoding="utf-8") as lfh:
                for r in llm_records:
                    lfh.write(json.dumps(r, ensure_ascii=False) + "\n")

            # Hit rate of the ruleset applied in this batch: share of files that broke under to_v and
            # were fixed by the rules alone (no LLM).
            b_stats["hit_rate"] = (round(b_stats["fixed_by_rules"] / b_stats["broken_new"], 4)
                                   if b_stats["broken_new"] else None)
            s = b_stats
            log_line("rule_gen_loop", f"[{b_tag}] results: {s['total']} files | {args.from_v} ok {s['old_ok']}, "
                     f"failed {s['old_failed']}, not needed {s['old_skipped']} | no change needed {s['unchanged_ok']} | broke under {args.to_v} "
                     f"{s['broken_new']}: fixed by rules {s['fixed_by_rules']}, by LLM {s['fixed_by_llm']}, "
                     f"deferred {s['deferred']}, blocked {s['blocked']}, failed {s['failed']}"
                     + (f", needs fix {s['needs_fix']}" if not use_llm else "") + f" | timeouts {s['timeouts']}, "
                     f"memory cap {s['memory_limits']} (worker restarts {s.get('worker_recycles', 0)}, "
                     f"retried {s.get('memory_retries', 0)}), worker crashes {s['worker_failures']} | hit rate "
                     + (f"{s['hit_rate']:.1%}" if s["hit_rate"] is not None else "n/a"))

            # Package <50MB topo-level release tarballs (ruleset + logs + migrated sources + .oleans).
            rel_txt_set = {r["path"] for r in batch_logs if new_status.get(r["module"]) == "ok"}
            extra_files = [
                (p, f"ruleset/{p.name}")
                for p in sorted(current_ruleset.iterdir()) if p.is_file()
            ] + [(b_out / "step2_logs.jsonl", f"logs/{b_tag}_step2_logs.jsonl")]
            rel_out = releases_dir / f"{b_tag}_r_{current_ruleset_idx:03d}"
            rel_manifest = pack_topo_tarballs.pack_release(
                args.step0_dir / "graph.jsonl", mig_src, rel_out,
                rows=[r for r in batch_logs if r.get("path") in rel_txt_set],
                build_dir=build_new, only_paths=rel_txt_set,
                max_bytes=args.max_tarball_bytes, materialize_levels=True,
                extra_files=extra_files,
            )

            b_stats["step3"] = step3_info
            b_stats["release_dir"] = str(rel_out)
            b_stats["release_tarballs"] = {
                "src": rel_manifest["total_src_tarballs"],
                "olean": rel_manifest["total_olean_tarballs"],
                "all_under_limit": rel_manifest["all_under_limit"],
                "oversized_skipped": len(rel_manifest.get("oversized_skipped", [])),
            }
            (b_out / "batch_summary.json").write_text(json.dumps(b_stats, indent=2) + "\n", encoding="utf-8")
            all_batch_summaries.append(b_stats)
            update_graph_status(out_dir, batch_logs, by_mod, old_status, new_status)
            # Files fixed by hand: re-check the files blocked behind them now (level by level), rather
            # than at the next ruleset change.
            human_fixed = [r["module"] for r in batch_logs if r.get("status") == "fixed_by_human"]
            if human_fixed:
                if rdeps is None:
                    rdeps = defaultdict(list)
                    for r in rows:
                        for d in r.get("deps", ()):
                            rdeps[d].append(r["module"])
                seen_h, stack = set(), list(human_fixed)
                while stack:
                    for d in rdeps.get(stack.pop(), ()):
                        if d not in seen_h and new_status.get(d) == "blocked":
                            seen_h.add(d)
                            stack.append(d)
                            pend = recheck_pending.setdefault(str(by_mod[d].get("depth", 0)), [])
                            if d not in pend:
                                pend.append(d)
                if seen_h and recheck_index is None:
                    recheck_index = BrokenIndex(out_dir / "broken.jsonl")
            try:
                f_counts = failures.update(out_dir, read_originals=_read_originals, rulesets_dir=rulesets_dir,
                                           file_url=_file_url, batch_logs=batch_logs)
                b_stats["not_migrated"] = f_counts
                (b_out / "batch_summary.json").write_text(json.dumps(b_stats, indent=2) + "\n", encoding="utf-8")
            except Exception as exc:      # the export must never stop the run
                log_line("rule_gen_loop", f"[{b_tag}] failures/ export failed: {type(exc).__name__}: {exc}"[:300])
            _save_state(b_idx)
            if publisher is not None:
                publisher.submit(b_tag)   # background commit; never blocks or aborts the loop
    except BaseException:
        if publisher is not None:
            publisher.stop()              # don't wait for uploads on a crash; pending ones retry on --resume
            publisher = None
        raise
    finally:
        if publisher is not None:
            hf_status = publisher.finish()   # normal end: wait for queued commits
        if own_pools:
            old_pool.close()
            new_pool.close()
        if own_sqsh and sqsh_archive is not None:
            sqsh_archive.close()

    run_summary = {
        "from": args.from_v,
        "to": args.to_v,
        "init_rules": args.init_rules,
        "final_ruleset": f"r_{current_ruleset_idx:03d}",
        "batches_completed": len(all_batch_summaries),
        "level_retry_batches": sum(1 for b in all_batch_summaries if b.get("level_retry")),
        "resumed_after_batch": completed,
        "final_status_counts": dict(sorted(_count_values(new_status).items())),
        "wall_seconds": round(time.monotonic() - t_loop, 3),
        "hf_push": hf_status,
        "formalpedia": formalpedia,
        "batches": all_batch_summaries,
    }
    (out_dir / "run_summary.json").write_text(json.dumps(run_summary, indent=2) + "\n", encoding="utf-8")
    return run_summary


GRAPH_STATUS = "graph_status.jsonl.gz"
_FIXED_BY = {"fixed_by_rules": "rules", "fixed_by_llm": "llm", "fixed_by_human": "human"}


def update_graph_status(out_dir: Path, batch_logs: list[dict], by_mod: dict, old_status: dict,
                        new_status: dict) -> int:
    """Merge a finished batch into OUT/graph_status.jsonl.gz: the Step 0 graph rows of every file
    processed so far, each with what the upgrade did to it. A file seen again (deferred, level retry)
    is replaced by its latest record. Streams the previous file, so memory is bounded by the batch.

    Per line: module, path, depth, topo_rank, deps, mathlib_imports (from graph.jsonl), and
      status       last detailed outcome (unchanged_ok, fixed_by_rules, fixed_by_llm, deferred, source_error, ...)
      new_status   final state under the target version: ok / error / blocked / olean_emit_failed /
                   needs_fix (--no-llm: waiting for better rules), null while the file is still deferred
      old_status   state under the source version: ok / error / null (not needed: --old-check lazy)
      changed      the published file differs from the original (fixed by rules or by the LLM)
      fixed_by     "rules" / "llm" / null
      batch, ruleset, llm_calls, rule_edits (count)
    Returns the number of files in the file."""
    path = out_dir / GRAPH_STATUS
    tmp = path.with_name(path.name + ".partial")
    fresh = {r["module"]: r for r in batch_logs}
    n = 0
    with gzip.open(tmp, "wt", encoding="utf-8") as out:
        if path.is_file():
            with gzip.open(path, "rt", encoding="utf-8") as fh:
                for line in fh:
                    if json.loads(line)["module"] not in fresh:
                        out.write(line)
                        n += 1
        for mod, r in fresh.items():
            row = by_mod.get(mod) or {}
            status = r.get("status")
            out.write(json.dumps({
                "module": mod, "path": r.get("path"),
                "depth": row.get("depth", r.get("depth")), "topo_rank": row.get("topo_rank", r.get("topo_rank")),
                "deps": list(row.get("deps", ())), "mathlib_imports": list(row.get("mathlib_imports", ())),
                "status": status, "new_status": new_status.get(mod), "old_status": old_status.get(mod),
                "changed": status in _FIXED_BY, "fixed_by": _FIXED_BY.get(status),
                "batch": r.get("batch"), "ruleset": r.get("ruleset"),
                "llm_calls": r.get("llm_calls", 0), "rule_edits": len(r.get("rule_edits") or []),
            }, ensure_ascii=False) + "\n")
            n += 1
    tmp.replace(path)
    return n


RULEGEN_POOL_CAP = 100      # max carried-over repairs (and unresolved files) waiting for Step 3


# Short labels for the progress bar's outcome tally (other statuses are shown with spaces for "_").
_OUTCOME_LABELS = {
    "unchanged_ok": "no change",
    "fixed_by_rules": "fixed by rules",
    "fixed_by_llm": "fixed by LLM",
    "fixed_by_human": "fixed by hand",
    "source_error": "original fails to compile",
    "source_timeout": "original timed out",
    "source_worker_failure": "Lean worker crashed (original)",
    "source_blocked": "blocked by a dependency",
    "timeout": "timed out",
    "needs_fix": "needs fix (to the rule lab)",
    "memory_limit": "hit the memory cap",
    "source_memory_limit": "original hit the memory cap",
    "worker_failure": "Lean worker crashed",
}


def _import_key(row: dict) -> tuple:
    """Approximates a file's import header (Mathlib imports + corpus deps) for grouping."""
    return (tuple(sorted(row.get("mathlib_imports", ()))), tuple(sorted(row.get("deps", ()))))


def _infra_failure(d: dict) -> str | None:
    """'timeout' / 'memory_limit' / 'worker_failure' when a check failed for reasons that say nothing about the file's
    Lean (see lean_worker_pool: the worker was killed after --timeout, crashed, or desynced)."""
    errs = d.get("errors") or []
    if errs == ["timeout"]:
        return "timeout"
    # Hit the per-worker memory cap (--worker-memory-mb, `lean -M`): a resource limit, not a Lean error.
    if any(lean_worker_pool.MEMORY_LIMIT_MSG in str(e) for e in errs):
        return "memory_limit"
    if errs and str(errs[0]).startswith(("worker crashed", "worker exited unexpectedly", "worker protocol desync")):
        return "worker_failure"
    return None


RECHECK_STATUSES = ("needs_fix", "blocked")


def _tried_key(rules_out: str, manual_text: str | None) -> str:
    """What a needs_fix file was tried with: the rules' output, plus the manual fix if there was one."""
    return _sha1(rules_out) if manual_text is None else _sha1(rules_out + "\0manual\0" + manual_text)


def _sha1(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


class BrokenIndex:
    """Latest OUT/broken.jsonl record per module, read on demand (only file offsets kept in memory)."""

    def __init__(self, path: Path):
        self.path, self.offsets = path, {}
        if path.is_file():
            pos = 0
            with path.open("rb") as fh:
                for line in fh:
                    try:
                        self.offsets[json.loads(line)["module"]] = pos
                    except (ValueError, KeyError):
                        pass
                    pos += len(line)

    def get(self, mod: str) -> dict | None:
        off = self.offsets.get(mod)
        if off is None:
            return None
        with self.path.open("rb") as fh:
            fh.seek(off)
            return json.loads(fh.readline())


def _watched_ruleset(watch_dir, seen_version, rulesets_dir: Path, next_idx: int) -> str | None:
    """If `watch_dir` (published by scripts/rule_lab.py) holds a ruleset newer than `seen_version`,
    copy it to rulesets_dir/r_<next_idx> and return its version; else None."""
    if not watch_dir:
        return None
    try:
        version = (Path(watch_dir) / "VERSION").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not version or version == seen_version:
        return None
    dst = rulesets_dir / f"r_{next_idx:03d}"
    try:
        shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(Path(watch_dir), dst, ignore=shutil.ignore_patterns("__pycache__", "VERSION"))
        if (Path(watch_dir) / "VERSION").read_text(encoding="utf-8").strip() != version:
            raise OSError("ruleset replaced while copying")
    except OSError as exc:            # the lab is publishing right now: try again at the next batch
        shutil.rmtree(dst, ignore_errors=True)
        log_line("rule_gen_loop", f"could not pick up {watch_dir} yet ({exc})")
        return None
    return version


def _pool_memory_stats(*pools) -> dict:
    out: dict = defaultdict(int)
    for p in pools:
        for k, v in (p.memory_stats() if hasattr(p, "memory_stats") else {}).items():
            out[k] += v
    return dict(out)


def _check_memory_cap(old_pool, new_pool, rows: list[dict], memory_mb: int) -> None:
    """Fail fast if --worker-memory-mb is too low for a worker to start and import what the corpus
    imports (otherwise every file would be recorded as 'memory_limit'). Also warms both pools."""
    header = "import Mathlib\n" if any(r.get("mathlib_imports") for r in rows[:1000]) else ""
    for name, pool in (("old", old_pool), ("new", new_pool)):
        d = pool.check_detailed("UlaMemoryCapCheck", header + "theorem ula_ok : True := trivial\n", timeout=1800)
        if not d["ok"] and _infra_failure(d) == "memory_limit":
            raise SystemExit(f"--worker-memory-mb {memory_mb} is too low: the {name} Lean worker cannot even "
                             f"{'import Mathlib' if header else 'start'} under it. Raise it (WORKER_MEMORY_MB, or "
                             "more --mem / fewer PERSISTENT_WORKERS) or pass 0 for no cap.")
        if not d["ok"]:
            log_line("rule_gen_loop", f"WARNING: {name} startup check failed: {'; '.join(map(str, d['errors'][:2]))[:300]}")


def _check_formalpedia_commit(args) -> dict | None:
    """The Formalpedia commit of this run. Refuses a snapshot that differs from the one Step 0 used
    (the dependency graph and batches would not match the files)."""
    stats_path = Path(args.step0_dir) / "stats.json"
    step0 = (json.loads(stats_path.read_text(encoding="utf-8")).get("formalpedia") or {}) if stats_path.is_file() else {}
    here = corpus_source.find(Path(args.src), getattr(args, "source_info", None))
    if here and step0.get("commit") and here["commit"] != step0["commit"]:
        raise ValueError(f"Step 0 ({args.step0_dir}) was built from Formalpedia {step0['commit'][:12]} but --src is "
                         f"{here['commit'][:12]}; rerun Step 0 on this snapshot")
    info = here or (step0 if step0.get("commit") else None)
    if info is None:
        log_line("rule_gen_loop", "WARNING: Formalpedia commit unknown (no source info for --src or in Step 0 stats)")
    else:
        log_line("rule_gen_loop", f"Formalpedia {info.get('repo', '')} @ {info['commit'][:12]}")
    return info


def _count_values(d: dict) -> dict:
    out: dict = defaultdict(int)
    for v in d.values():
        out[v] += 1
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--step0-dir", type=Path, required=True, help="Output directory from fp_step0_graph.py")
    ap.add_argument("--src", type=Path, required=True, help="Original v4.33.1 Formalpedia tree or .sqsh archive")
    ap.add_argument("--sqsh-prefix", default="", help="Subdirectory prefix inside .sqsh archive (e.g. envs/0df444a)")
    ap.add_argument("--keep-staged-src", action="store_true", help="Keep per-batch staged .lean files when reading .sqsh")
    ap.add_argument("--old-ws", type=Path, required=True, help="Lake workspace for source version (v4.33.1)")
    ap.add_argument("--new-ws", type=Path, required=True, help="Lake workspace for target version (v4.34.0)")
    ap.add_argument("--out", type=Path, required=True, help="Output directory for rulesets, logs, and releases")
    ap.add_argument("--from", dest="from_v", default="v4.33.1")
    ap.add_argument("--to", dest="to_v", default="v4.34.0")
    ap.add_argument("--secrets", type=Path, default=REPO / "secrets.json")
    ap.add_argument("--fixer-profile", default="fixer")
    ap.add_argument("--rulegen-profile", default="rule_gen")
    ap.add_argument("--init-rules", choices=("empty", "auto", "full"), default="empty")
    ap.add_argument("--batch-base-size", type=int, default=100)
    ap.add_argument("--max-batch-size", type=int)
    ap.add_argument("--max-batches", type=int)
    ap.add_argument("--max-llm-attempts", type=int, default=3)
    ap.add_argument("--defer-failed", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--max-deferrals", type=int, default=2)
    ap.add_argument("--regression-sample-size", type=int, default=50)
    ap.add_argument("--source-info", type=Path, default=None,
                    help="<image>.source.json naming the Formalpedia commit (default: next to an image --src)")
    ap.add_argument("--max-rulegen-attempts", type=int, default=3,
                    help="Ask the rule-gen LLM again (with feedback) when its ruleset does not raise the resolution rate")
    ap.add_argument("-j", "--jobs", type=int, default=8, help="Parallel workers per topological depth level")
    ap.add_argument("--persistent-workers", type=int, default=8)
    ap.add_argument("--worker-memory-mb", type=int, default=0,
                    help="Memory cap per Lean worker in MB (`lean -M`; 0 = none). A file that needs more is "
                         "recorded as 'memory_limit' (never sent to the LLM) instead of the job running out of memory")
    ap.add_argument("--worker-threads", type=int, default=0,
                    help="Threads per Lean worker (`lean -j`; 0 = Lean's default, all cores)")
    ap.add_argument("--llm", action=argparse.BooleanOptionalAction, default=True,
                    help="--no-llm: publish what compiles unchanged or after the rules, record every file still "
                         "broken in OUT/broken.jsonl (for scripts/rule_lab.py); no fixer, no rule synthesis")
    ap.add_argument("--recheck", action=argparse.BooleanOptionalAction, default=True,
                    help="With --no-llm: whenever the ruleset changed, re-check needs_fix / blocked files level by "
                         "level at the next level boundary (and at the end)")
    ap.add_argument("--recheck-every", type=int, default=10,
                    help="Re-check at the latest after this many batches once the ruleset changed (default 10)")
    ap.add_argument("--watch-ruleset", type=Path, default=None,
                    help="Before each batch, switch to the ruleset in this directory when its VERSION changes "
                         "(written by scripts/rule_lab.py --watch)")
    ap.add_argument("--adopt-ruleset", type=Path, default=None,
                    help="Use this ruleset directory (e.g. LAB/current) for all batches from here on, as the next r_<i>")
    ap.add_argument("--min-rulegen-unresolved", type=int, default=5,
                    help="Run Step 3 (rule synthesis) once at least this many files were not fixed by the current "
                         "ruleset; until then they carry over to later batches (a level that closes with deferred "
                         "files runs Step 3 anyway)")
    ap.add_argument("--stage-dir", type=Path, default=None,
                    help="node-local directory to copy the Lean toolchains and library .oleans to before "
                         "starting workers (skipped if there is not enough space)")
    ap.add_argument("--old-check", choices=("lazy", "eager"), default="lazy",
                    help="lazy (default): check a file under --from only when it fails under --to, "
                         "building dependencies' --from .oleans on demand; eager: check every file")
    ap.add_argument("--emit-all-old-oleans", action="store_true",
                    help="Also emit v4.33.1 .olean files for leaf modules (in_degree == 0)")
    ap.add_argument("--skip-new-leaf-oleans", action="store_true",
                    help="Skip v4.34.0 .olean emission for leaf modules (in_degree == 0) when not tarring all .oleans")
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--max-tarball-bytes", type=int, default=pack_topo_tarballs.DEFAULT_MAX_BYTES)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--resume", action="store_true",
                    help="Continue after the last completed batch recorded in OUT/loop_state.json "
                         "instead of re-initializing r_000")
    ap.add_argument("--hf-repo", help="Hugging Face dataset repo (user/name). After every batch, commit its release "
                                      "tarballs, the ruleset it used, its logs and an updated README (scripts/hf_push.py)")
    ap.add_argument("--hf-private", action="store_true",
                    help="Create the --hf-repo dataset as private if it does not exist (default: public)")
    args = ap.parse_args()
    summary = run_loop(args)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
