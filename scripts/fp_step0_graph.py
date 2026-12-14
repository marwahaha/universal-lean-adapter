#!/usr/bin/env python3
"""Step 0: Build the Formalpedia dependency graph, topological order, and structural statistics.

Scans Definitions/, Theorems/, and Solutions/ under --src, parses module imports in parallel,
computes connected components, iterative DAG depths, topological ordering, doubling-batch
schedule preview (|b_1| = 100, |b_2| = 200, ...), and writes graph artifacts + stats.{json,md}.

  python3 scripts/fp_step0_graph.py --src /path/to/formalpedia/envs/0df444a \\
      --out out/step0_fp -j 16 [--batch-base-size 100] [--write-batches]
"""
import argparse
import concurrent.futures as cf
import gzip
import heapq
import json
import math
import os
import re
import sys
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import corpus_source
import squashfs_reader
from progress import ProgressTracker, log_line

IMPORT_RE = re.compile(r"^\s*(?:(?:public|private)\s+)?(?:meta\s+)?import\s+(?:all\s+)?(\S+)")
CORPUS_TARGETS = ("Definitions", "Theorems", "Solutions")
KIND_RANK = {"Definitions": 0, "Theorems": 1, "Solutions": 2}


def parse_header_lines(line_iter, targets: tuple[str, ...], *, count_lines: bool = False) -> tuple[list[str], list[str], int]:
    """Parse import lines from an iterator; return (corpus_deps, ext_imports, lines_seen)."""
    corpus_deps: list[str] = []
    ext_imports: list[str] = []
    in_comment = False
    lines = 0
    for line in line_iter:
        lines += 1
        s = line.strip()
        if in_comment:
            in_comment = "-/" not in s
            continue
        if s.startswith("/-"):
            in_comment = "-/" not in s[2:]
            continue
        if not s or s.startswith("--") or s == "module" or s.startswith("prelude"):
            continue
        m = IMPORT_RE.match(line)
        if not m:
            if not count_lines:
                break
            for _ in line_iter:
                lines += 1
            break
        imp = m.group(1)
        prefix = imp.split(".", 1)[0]
        if prefix in targets:
            corpus_deps.append(imp)
        else:
            ext_imports.append(imp)
    return corpus_deps, ext_imports, lines


def parse_file_header(path: Path, targets: tuple[str, ...], *, count_lines: bool = False) -> tuple[list[str], list[str], int, int]:
    """Read only until the header ends (unless count_lines=True); return (corpus_deps, ext_imports, bytes, lines)."""
    size = path.stat().st_size
    with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
        corpus_deps, ext_imports, lines = parse_header_lines(fh, targets, count_lines=count_lines)
    return corpus_deps, ext_imports, size, lines


def _percentile(sorted_vals: list[int | float], q: float) -> int | float:
    if not sorted_vals:
        return 0
    idx = min(len(sorted_vals) - 1, max(0, math.ceil(q * len(sorted_vals)) - 1))
    return sorted_vals[idx]


def summarize_distribution(vals: list[int]) -> dict:
    if not vals:
        return {"count": 0, "min": 0, "median": 0, "p90": 0, "p99": 0, "max": 0, "mean": 0.0}
    s = sorted(vals)
    return {
        "count": len(s),
        "min": s[0],
        "median": _percentile(s, 0.50),
        "p90": _percentile(s, 0.90),
        "p99": _percentile(s, 0.99),
        "max": s[-1],
        "mean": round(sum(s) / len(s), 3),
    }


def connected_components(nodes: list[str], deps: dict[str, list[str]]) -> tuple[dict[str, str], list[list[str]]]:
    parent = {m: m for m in nodes}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str):
        ra, rb = find(a), find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    for m in nodes:
        for d in deps.get(m, ()):
            if d in parent:
                union(m, d)

    groups: dict[str, list[str]] = defaultdict(list)
    for m in nodes:
        groups[find(m)].append(m)
    comps = [sorted(v) for _, v in sorted(groups.items())]
    comp_id_of: dict[str, str] = {}
    for idx, comp in enumerate(comps):
        cid = f"comp_{idx:06d}"
        for m in comp:
            comp_id_of[m] = cid
    return comp_id_of, comps


def strongly_connected_components(nodes: list[str], deps: dict[str, list[str]],
                                  valid: set[str]) -> list[list[str]]:
    """Iterative Tarjan SCC over dependency edges (module -> dep). Members of each SCC are sorted."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    sccs: list[list[str]] = []
    counter = 0
    for root in nodes:
        if root in index:
            continue
        work = [(root, iter([d for d in deps.get(root, ()) if d in valid]))]
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        while work:
            v, it = work[-1]
            advanced = False
            for w in it:
                if w not in index:
                    index[w] = low[w] = counter
                    counter += 1
                    stack.append(w)
                    on_stack.add(w)
                    work.append((w, iter([d for d in deps.get(w, ()) if d in valid])))
                    advanced = True
                    break
                if w in on_stack:
                    low[v] = min(low[v], index[w])
            if advanced:
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[v])
            if low[v] == index[v]:
                comp = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    comp.append(w)
                    if w == v:
                        break
                sccs.append(sorted(comp))
    return sccs


def find_cycles(nodes: list[str], deps: dict[str, list[str]], valid: set[str]) -> list[list[str]]:
    """Return SCCs that form import cycles (size > 1, or a module importing itself)."""
    return [
        c for c in strongly_connected_components(nodes, deps, valid)
        if len(c) > 1 or c[0] in deps.get(c[0], ())
    ]


def _condensation_order(nodes: list[str], deps: dict[str, list[str]],
                        valid: set[str]) -> tuple[list[list[str]], dict[str, int]]:
    """SCCs of the subgraph induced by `nodes`, in deterministic dependency-first order."""
    node_set = set(nodes)
    sub_valid = valid & node_set
    sccs = strongly_connected_components(sorted(node_set), deps, sub_valid)
    scc_of = {m: i for i, comp in enumerate(sccs) for m in comp}
    preds: dict[int, set[int]] = defaultdict(set)   # scc -> dep sccs
    succs: dict[int, set[int]] = defaultdict(set)
    for m in node_set:
        for d in deps.get(m, ()):
            if d in sub_valid and scc_of[d] != scc_of[m]:
                preds[scc_of[m]].add(scc_of[d])
                succs[scc_of[d]].add(scc_of[m])
    indeg = {i: len(preds[i]) for i in range(len(sccs))}
    heap = [(sccs[i][0], i) for i in indeg if indeg[i] == 0]
    heapq.heapify(heap)
    order: list[list[str]] = []
    pos: dict[str, int] = {}
    while heap:
        _, i = heapq.heappop(heap)
        for m in sccs[i]:
            pos[m] = len(order)
        order.append(sccs[i])
        for j in succs[i]:
            indeg[j] -= 1
            if indeg[j] == 0:
                heapq.heappush(heap, (sccs[j][0], j))
    return order, pos


def topological_order(nodes: list[str], deps: dict[str, list[str]],
                      rdeps: dict[str, list[str]]) -> tuple[list[str], list[str]]:
    """Deterministic Kahn topological sort; returns (ordered_nodes, cycle_nodes).

    Nodes Kahn cannot order (import cycles and everything downstream of them) are appended in
    dependency-first order of their strongly connected components, so no module precedes a
    dependency outside its own cycle. `cycle_nodes` lists only actual cycle members.
    """
    indeg: dict[str, int] = {}
    heap: list[tuple[int, int, str]] = []
    for m in nodes:
        valid_deps = [d for d in deps.get(m, ()) if d in rdeps]
        indeg[m] = len(valid_deps)
        if indeg[m] == 0:
            kind = m.split(".", 1)[0]
            heapq.heappush(heap, (KIND_RANK.get(kind, 9), -len(rdeps[m]), m))

    ordered: list[str] = []
    seen = set()
    while heap:
        _, _, m = heapq.heappop(heap)
        if m in seen:
            continue
        seen.add(m)
        ordered.append(m)
        for nxt in rdeps.get(m, ()):
            indeg[nxt] -= 1
            if indeg[nxt] == 0:
                kind = nxt.split(".", 1)[0]
                heapq.heappush(heap, (KIND_RANK.get(kind, 9), -len(rdeps[nxt]), nxt))

    leftover = [m for m in nodes if m not in seen]
    cycle_nodes: list[str] = []
    if leftover:
        # Malformed import cycles: order leftover SCCs dependency-first so downstream steps have a total order.
        comps, _ = _condensation_order(leftover, deps, set(rdeps))
        for comp in comps:
            ordered.extend(comp)
            if len(comp) > 1 or comp[0] in deps.get(comp[0], ()):
                cycle_nodes.extend(comp)
    return ordered, sorted(cycle_nodes)


def compute_depths(ordered: list[str], deps: dict[str, list[str]], valid: set[str]) -> dict[str, int]:
    """Iterative longest-path depth from leaves (depth=0).

    Each import cycle (SCC) is treated as one unit: all members share depth 1 + max over every
    dependency outside the cycle, so a module is always deeper than every dependency outside its cycle.
    """
    comps, _ = _condensation_order(ordered, deps, valid)
    depths: dict[str, int] = {}
    for comp in comps:
        members = set(comp)
        ext = [depths[d] for m in comp for d in deps.get(m, ()) if d in valid and d not in members and d in depths]
        dep_val = (1 + max(ext)) if ext else 0
        for m in comp:
            depths[m] = dep_val
    return depths



def _count_lines(path: Path) -> int:
    n = 0
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 24), b""):
            n += chunk.count(b"\n")
    return n


def snapshot_completeness(corpus_root: Path | None, resolved_edges: int, missing_edges: int) -> dict:
    """Flag an incomplete corpus copy.

    A complete Formalpedia environment has (almost) no imports of corpus modules that are absent
    (upstream MANIFEST.json reports unresolved_statement_imports == []). It also ships its own edge
    list as graph-NNN.jsonl (one line per edge), which we compare against the edges we parsed.
    """
    import_edges = resolved_edges + missing_edges
    out: dict = {"import_edges_parsed": import_edges, "resolved_fraction":
                 round(resolved_edges / import_edges, 4) if import_edges else 1.0,
                 "upstream_graph_edges": None, "upstream_graph_shards": 0, "warnings": []}
    if import_edges and missing_edges > 0.01 * import_edges:
        out["warnings"].append(
            f"{missing_edges:,} of {import_edges:,} corpus imports ({100 * missing_edges / import_edges:.1f}%) "
            f"point at modules not in this snapshot; the corpus copy is probably incomplete "
            f"(see missing_deps.jsonl)")
    shards = sorted(corpus_root.glob("graph-*.jsonl")) if corpus_root is not None else []
    if shards:
        upstream = sum(_count_lines(p) for p in shards)
        out["upstream_graph_edges"], out["upstream_graph_shards"] = upstream, len(shards)
        # Upstream edges are per theorem (statement/solution), not per file, so only a large gap is a signal.
        if upstream and resolved_edges < 0.5 * upstream:
            out["warnings"].append(
                f"upstream graph-*.jsonl lists {upstream:,} edges but only {resolved_edges:,} resolve here "
                f"({100 * resolved_edges / upstream:.1f}%)")
    return out


def doubling_batches(ordered: list, base_size: int, max_batch_size: int | None = None,
                     level_of=None) -> list[list]:
    """Partition `ordered` into batches b_1, b_2, ... whose nominal size doubles every batch.

    Batch i has nominal size base_size * 2^(i-1) (capped at max_batch_size). With `level_of`
    (item -> topological depth), every batch holds items of a single level only: levels are taken
    in increasing depth, items keep their `ordered` order within a level, and a batch's size is
    min(items left in its level, nominal size). The doubling continues across levels.
    Without `level_of`, batches are contiguous slices of `ordered`.
    """
    if base_size < 1:
        raise ValueError("--batch-base-size must be >= 1")
    if level_of is None:
        groups = [list(ordered)]
    else:
        by_level: dict[int, list] = defaultdict(list)
        for item in ordered:
            by_level[int(level_of(item))].append(item)
        groups = [by_level[d] for d in sorted(by_level)]
    batches: list[list] = []
    cap = base_size if max_batch_size is None else min(base_size, max_batch_size)
    for group in groups:
        idx = 0
        while idx < len(group):
            end = min(len(group), idx + cap)
            batches.append(group[idx:end])
            idx = end
            cap *= 2
            if max_batch_size is not None:
                cap = min(cap, max_batch_size)
    return batches


def build_step0(src: Path, out_dir: Path, targets: tuple[str, ...], *,
                workers: int = 16, batch_base_size: int = 100,
                max_batch_size: int | None = None, write_batches: bool = False,
                exclude_mods: set[str] | None = None, count_lines: bool = False,
                progress_every: float = 15.0, sqsh_prefix: str = "",
                archive=None, source_info: dict | None = None) -> dict:
    t0 = time.monotonic()
    src = src.resolve()
    # Which Formalpedia commit this snapshot is (sidecar written by fetch_formalpedia.slurm).
    if source_info is None:
        source_info = corpus_source.find(src)
    if source_info is None:
        log_line("step0", "WARNING: Formalpedia commit unknown (no <image>.source.json; pass --source-info "
                          "or record it with scripts/corpus_source.py record)")
    out_dir.mkdir(parents=True, exist_ok=True)
    excluded = exclude_mods or set()

    use_sqsh = archive is not None or squashfs_reader.is_squashfs_path(src)
    own_archive = False
    corpus_root: Path | None = None  # set in directory mode; used for the upstream graph-*.jsonl cross-check
    if use_sqsh and archive is None:
        archive = squashfs_reader.SquashFSArchive(src, prefix=sqsh_prefix)
        own_archive = True

    deps: dict[str, list[str]] = {}
    ext_imports: dict[str, list[str]] = {}
    rel_paths: dict[str, str] = {}
    sizes: dict[str, int] = {}
    line_counts: dict[str, int] = {}
    ext_counter: Counter = Counter()

    try:
        if use_sqsh:
            log_line("step0", f"listing .lean files inside SquashFS {src} (prefix={sqsh_prefix or '/'}, backend={archive.backend})")
            sq_entries = [
                (mod, rel, sz) for mod, rel, sz in archive.list_lean_files(targets)
                if mod not in excluded
            ]
            log_line("step0", f"found {len(sq_entries)} .lean files in .sqsh; scanning headers without full unpack")
            tracker = ProgressTracker("step0:scan", total=len(sq_entries), interval_s=progress_every, heartbeat_s=30.0)
            tracker.start(detail=f"sqsh={archive.backend} workers={workers}")
            try:
                if archive.backend == "pysquashfs":
                    for mod, rel, sz in sq_entries:
                        text = archive.read_text(rel)
                        c_deps, e_imps, nlines = parse_header_lines(
                            iter(text.splitlines(keepends=True)), targets, count_lines=count_lines,
                        )
                        deps[mod] = c_deps
                        ext_imports[mod] = e_imps
                        rel_paths[mod] = rel
                        sizes[mod] = sz if sz > 0 else len(text.encode("utf-8"))
                        line_counts[mod] = nlines
                        ext_counter.update(e_imps)
                        tracker.step(1, item=mod)
                else:
                    # Extract in bounded chunks into temp dir and delete each chunk immediately.
                    chunk_size = 5000
                    for start in range(0, len(sq_entries), chunk_size):
                        chunk = sq_entries[start:start + chunk_size]
                        with tempfile.TemporaryDirectory(prefix="step0-sqsh-") as ctmp:
                            croot = Path(ctmp)
                            archive.extract_subset([rel for _, rel, _ in chunk], croot)
                            with cf.ThreadPoolExecutor(max(1, workers)) as ex:
                                items = [(mod, rel, croot / rel) for mod, rel, _ in chunk]
                                for mod, rel, c_deps, e_imps, sz, nlines in ex.map(
                                    lambda it: (it[0], it[1], *parse_file_header(it[2], targets, count_lines=count_lines)),
                                    items, chunksize=64,
                                ):
                                    deps[mod] = c_deps
                                    ext_imports[mod] = e_imps
                                    rel_paths[mod] = rel
                                    sizes[mod] = sz
                                    line_counts[mod] = nlines
                                    ext_counter.update(e_imps)
                                    tracker.step(1, item=mod)
            finally:
                tracker.finish()
        else:
            src_dir = squashfs_reader.resolve_corpus_dir(src, targets)
            corpus_root = src_dir
            log_line("step0", f"scanning .lean files under {src_dir} targets={list(targets)}")
            files: list[tuple[str, str, Path]] = []
            for target in targets:
                root = src_dir / target
                if not root.is_dir():
                    continue
                for dirpath, _, filenames in os.walk(root):
                    for fn in filenames:
                        if not fn.endswith(".lean"):
                            continue
                        full = Path(dirpath) / fn
                        rel = full.relative_to(src_dir).as_posix()
                        mod = rel[:-5].replace("/", ".")
                        if mod in excluded:
                            continue
                        files.append((mod, rel, full))

            files.sort(key=lambda item: item[0])
            log_line("step0", f"found {len(files)} .lean files; parsing headers with {workers} workers")

            tracker = ProgressTracker("step0:scan", total=len(files), interval_s=progress_every, heartbeat_s=30.0)
            tracker.start(detail=f"workers={workers}")

            def _scan_one(item: tuple[str, str, Path]):
                mod, rel, full = item
                c_deps, e_imps, sz, nlines = parse_file_header(full, targets, count_lines=count_lines)
                return mod, rel, c_deps, e_imps, sz, nlines

            try:
                with cf.ThreadPoolExecutor(max(1, workers)) as ex:
                    for mod, rel, c_deps, e_imps, sz, nlines in ex.map(_scan_one, files, chunksize=64):
                        deps[mod] = c_deps
                        ext_imports[mod] = e_imps
                        rel_paths[mod] = rel
                        sizes[mod] = sz
                        line_counts[mod] = nlines
                        ext_counter.update(e_imps)
                        tracker.step(1, item=mod)
            finally:
                tracker.finish()
    finally:
        if own_archive and archive is not None:
            archive.close()

    nodes = sorted(deps)
    valid = set(nodes)
    rdeps: dict[str, list[str]] = {m: [] for m in nodes}
    missing_refs: list[dict] = []
    total_edges = 0
    for m in nodes:
        for d in deps[m]:
            if d in valid:
                rdeps[d].append(m)
                total_edges += 1
            else:
                missing_refs.append({"module": m, "missing_dep": d})

    log_line("step0", f"computing components, topological order, and depths ({len(nodes)} nodes, {total_edges} edges)")
    comp_id_of, comps = connected_components(nodes, deps)
    ordered, cycle_nodes = topological_order(nodes, deps, rdeps)
    cycles = find_cycles(nodes, deps, valid) if cycle_nodes else []
    if cycles:
        log_line("step0", f"WARNING: {len(cycles)} import cycle(s) involving {len(cycle_nodes)} modules; "
                 f"cycle members share a depth, e.g. {cycles[0][:5]}")
    depths = compute_depths(ordered, deps, valid)
    topo_rank = {m: idx for idx, m in enumerate(ordered)}

    # Write topo_order.txt, edges.tsv.gz, and graph.jsonl.
    (out_dir / "topo_order.txt").write_text(
        "\n".join(rel_paths[m] for m in ordered) + ("\n" if ordered else ""),
        encoding="utf-8",
    )
    with gzip.open(out_dir / "edges.tsv.gz", "wt", encoding="utf-8") as efh:
        for m in ordered:
            for d in deps[m]:
                if d in valid:
                    efh.write(f"{m}\t{d}\n")

    with (out_dir / "graph.jsonl").open("w", encoding="utf-8") as gfh:
        for m in ordered:
            valid_ds = [d for d in deps[m] if d in valid]
            row = {
                "module": m,
                "path": rel_paths[m],
                "kind": m.split(".", 1)[0],
                "topo_rank": topo_rank[m],
                "depth": depths[m],
                "component_id": comp_id_of[m],
                "in_degree": len(rdeps[m]),
                "out_degree": len(valid_ds),
                "deps": valid_ds,
                "mathlib_imports": ext_imports[m],
                "bytes": sizes[m],
            }
            if count_lines:
                row["lines"] = line_counts[m]
            gfh.write(json.dumps(row) + "\n")

    # Every batch holds modules of one topological level (depth); sizes still double batch to batch.
    batches = doubling_batches(ordered, batch_base_size, max_batch_size=max_batch_size, level_of=depths.__getitem__)
    batch_summary = []
    if write_batches:
        bdir = out_dir / "batches"
        bdir.mkdir(parents=True, exist_ok=True)
        for stale in bdir.glob("b_*.txt"):   # a rerun into the same --out must not keep old batch files
            stale.unlink()
    for b_idx, mods in enumerate(batches, 1):
        kind_c = Counter(m.split(".", 1)[0] for m in mods)
        batch_summary.append({
            "batch": b_idx,
            "size": len(mods),
            "targets": dict(sorted(kind_c.items())),
            "level": depths[mods[0]] if mods else 0,
            "max_depth": max((depths[m] for m in mods), default=0),
        })
        if write_batches:
            (out_dir / "batches" / f"b_{b_idx:03d}.txt").write_text(
                "\n".join(rel_paths[m] for m in mods) + "\n",
                encoding="utf-8",
            )

    in_degs = [len(rdeps[m]) for m in nodes]
    out_degs = [sum(1 for d in deps[m] if d in valid) for m in nodes]
    depth_vals = [depths[m] for m in nodes]
    comp_sizes = [len(c) for c in comps]
    kind_counts = Counter(m.split(".", 1)[0] for m in nodes)

    top_hubs = [
        {"module": m, "in_degree": len(rdeps[m]), "depth": depths[m], "kind": m.split(".", 1)[0]}
        for m in sorted(nodes, key=lambda x: (-len(rdeps[x]), x))[:20]
    ]
    top_ext = [{"import": imp, "count": cnt} for imp, cnt in ext_counter.most_common(20)]
    top_comps = [
        {"component_id": comp_id_of[c[0]], "size": len(c), "sample_root": c[0]}
        for c in sorted(comps, key=lambda c: (-len(c), c[0]))[:10]
    ]

    completeness = snapshot_completeness(corpus_root, total_edges, len(missing_refs))
    for w in completeness["warnings"]:
        log_line("step0", f"WARNING: {w}")

    stats = {
        "formalpedia": source_info or {"commit": None},
        "completeness": completeness,
        "src": str(src),
        "targets": list(targets),
        "elapsed_seconds": round(time.monotonic() - t0, 3),
        "totals": {
            "files": len(nodes),
            "edges": total_edges,
            "bytes": sum(sizes.values()),
            "lines": sum(line_counts.values()) if count_lines else None,
            "by_kind": dict(sorted(kind_counts.items())),
            "missing_dep_edges": len(missing_refs),
            "cycle_nodes": len(cycle_nodes),
            "cycles": len(cycles),
            "standalone_files": sum(1 for c in comps if len(c) == 1),
            "components": len(comps),
        },
        "in_degree": summarize_distribution(in_degs),
        "out_degree": summarize_distribution(out_degs),
        "depth": summarize_distribution(depth_vals),
        "component_size": summarize_distribution(comp_sizes),
        "top_hubs": top_hubs,
        "top_external_imports": top_ext,
        "largest_components": top_comps,
        "cycle_warnings": [{"size": len(c), "members": c[:20]} for c in cycles[:20]],
        "doubling_batches": {
            "base_size": batch_base_size,
            "max_batch_size": max_batch_size,
            "num_batches": len(batches),
            "batches": batch_summary,
        },
    }
    if missing_refs:
        (out_dir / "missing_deps.jsonl").write_text(
            "\n".join(json.dumps(r) for r in missing_refs) + "\n",
            encoding="utf-8",
        )
    (out_dir / "stats.json").write_text(json.dumps(stats, indent=2) + "\n", encoding="utf-8")

    md_lines = [
        "# Formalpedia Dependency Graph Statistics (Step 0)",
        "",
        f"- **Source:** `{src}`",
        (f"- **Formalpedia commit:** [`{corpus_source.short(source_info)}`]({corpus_source.tree_url(source_info)})"
         f" ({source_info.get('commit_date') or 'date unknown'})" if source_info
         else "- **Formalpedia commit:** unknown"),
        *[f"- **WARNING:** {w}" for w in completeness["warnings"]],
        f"- **Total files:** {len(nodes):,} ({', '.join(f'{k}: {v:,}' for k, v in sorted(kind_counts.items()))})",
        f"- **Total dependency edges:** {total_edges:,} (missing edges: {len(missing_refs):,}, cycle nodes: {len(cycle_nodes):,})",
        f"- **Total bytes:** {sum(sizes.values()):,}",
        f"- **Connected components:** {len(comps):,} (standalone: {stats['totals']['standalone_files']:,})",
        f"- **In-degree (dependents):** median={stats['in_degree']['median']}, p90={stats['in_degree']['p90']}, max={stats['in_degree']['max']}",
        f"- **Out-degree (imports):** median={stats['out_degree']['median']}, p90={stats['out_degree']['p90']}, max={stats['out_degree']['max']}",
        f"- **DAG depth:** median={stats['depth']['median']}, p90={stats['depth']['p90']}, max={stats['depth']['max']}",
        f"- **Doubling batches (base={batch_base_size}):** {len(batches)} batches",
        "",
        "## Top 10 Most-Imported Corpus Modules",
        "",
        "| Module | Kind | In-Degree | Depth |",
        "|---|---|---:|---:|",
        *[f"| `{h['module']}` | {h['kind']} | {h['in_degree']:,} | {h['depth']} |" for h in top_hubs[:10]],
        "",
        "## Doubling Batch Schedule Preview",
        "",
        "Each batch holds modules of a single level (depth); the nominal size doubles every batch.",
        "",
        "| Batch | Level | Size | Targets |",
        "|---:|---:|---:|---|",
        *[f"| b_{b['batch']} | {b['level']} | {b['size']:,} | {b['targets']} |" for b in batch_summary[:20]],
        "",
    ]
    (out_dir / "stats.md").write_text("\n".join(md_lines), encoding="utf-8")
    log_line("step0", f"DONE in {stats['elapsed_seconds']}s -> {out_dir}")
    return stats


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--src", type=Path, required=True, help="Formalpedia dir (or .sqsh archive)")
    ap.add_argument("--sqsh-prefix", default="", help="Subdirectory prefix inside .sqsh archive (e.g. envs/0df444a)")
    ap.add_argument("--out", type=Path, required=True, help="Output directory for graph.jsonl, topo_order.txt, stats.{json,md}")
    ap.add_argument("--targets", nargs="+", default=list(CORPUS_TARGETS))
    ap.add_argument("-j", "--workers", type=int, default=16)
    ap.add_argument("--batch-base-size", type=int, default=100, help="Size of b_1 for doubling batch preview")
    ap.add_argument("--max-batch-size", type=int, help="Optional ceiling on batch size")
    ap.add_argument("--write-batches", action="store_true", help="Write batches/b_001.txt ... manifest files")
    ap.add_argument("--exclude", nargs="*", type=Path, default=[], help="Files with module names or paths to exclude")
    ap.add_argument("--count-lines", action="store_true", help="Count full file lines instead of header-only scan")
    ap.add_argument("--progress-every", type=float, default=15.0)
    ap.add_argument("--source-info", type=Path, default=None,
                    help="<image>.source.json naming the Formalpedia commit (default: found next to an image --src)")
    args = ap.parse_args()

    excluded = set()
    for p in args.exclude:
        for line in p.read_text(encoding="utf-8").splitlines():
            tok = line.strip()
            if tok and not tok.startswith("#"):
                excluded.add(tok[:-5].replace("/", ".") if tok.endswith(".lean") else tok)

    stats = build_step0(
        args.src, args.out, tuple(args.targets),
        workers=args.workers,
        batch_base_size=args.batch_base_size,
        max_batch_size=args.max_batch_size,
        write_batches=args.write_batches,
        exclude_mods=excluded,
        count_lines=args.count_lines,
        progress_every=args.progress_every,
        sqsh_prefix=args.sqsh_prefix,
        source_info=corpus_source.find(args.src, args.source_info),
    )
    print(json.dumps(stats["totals"], indent=2))


if __name__ == "__main__":
    main()
