#!/usr/bin/env python3
"""Organize Lean source and .olean artifacts by topological level and pack into <50MB tarballs.

Every module at the same topological depth `d` is placed under `level_<d>/` and packed into
one or more gzipped tarballs strictly under --max-bytes (default 48,000,000 bytes < 50 MB).
Matching .olean artifacts for each source tarball are packed into separate <50MB tarballs.

  python3 scripts/pack_topo_tarballs.py --graph out/step0_fp/graph.jsonl \\
      --src OUT/src --build OUT/build --out releases/r_001
"""
import argparse
import hashlib
import json
import os
import shutil
import sys
import tarfile
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from progress import ProgressTracker, log_line

DEFAULT_MAX_BYTES = 48_000_000  # strictly < 50 MB (50,000,000 B)
OLEAN_EXTS = (".olean", ".olean.server", ".olean.private", ".ilean")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_tgz(items: list[tuple[Path, str]], out_path: Path):
    tmp = out_path.with_suffix(".tgz.partial")
    with tarfile.open(tmp, "w:gz") as tf:
        for src_path, arcname in items:
            tf.add(src_path, arcname=arcname, recursive=False)
    tmp.replace(out_path)


def pack_items_under_limit(items: list[tuple[Path, str]], out_dir: Path, prefix: str,
                           max_bytes: int, skipped: list[dict] | None = None) -> list[dict]:
    """Pack `(disk_path, archive_name)` entries into .tar.gz files each strictly < max_bytes.

    A single file that cannot fit even alone is skipped (not packed) and recorded in `skipped`.
    """
    if not items:
        return []
    out_dir.mkdir(parents=True, exist_ok=True)
    tarballs: list[dict] = []
    part = 1
    idx = 0
    n = len(items)

    while idx < n:
        batch: list[tuple[Path, str]] = []
        raw_sum = 0
        # Accumulate greedily up to 2.5x max_bytes uncompressed (gzip usually shrinks text/oleans),
        # then verify exact compressed size and shrink if needed.
        while idx < n:
            src_path, arcname = items[idx]
            sz = src_path.stat().st_size
            if batch and raw_sum + sz > int(max_bytes * 2.5):
                break
            batch.append((src_path, arcname))
            raw_sum += sz
            idx += 1

        out_path = out_dir / f"{prefix}_part_{part:03d}.tar.gz"
        _write_tgz(batch, out_path)
        while out_path.stat().st_size >= max_bytes:
            if len(batch) == 1:
                comp = out_path.stat().st_size
                out_path.unlink()
                log_line("pack_tarballs", f"WARNING: skipping oversized {batch[0][1]} "
                         f"(compressed={comp} >= max_bytes={max_bytes})")
                if skipped is not None:
                    skipped.append({"member": batch[0][1], "path": str(batch[0][0]),
                                    "compressed_bytes": comp, "max_bytes": max_bytes})
                batch = []
                break
            # Binary shrink by half of overflow to minimize tar rewrites.
            drop = max(1, len(batch) // 4)
            idx -= drop
            batch = batch[:-drop]
            _write_tgz(batch, out_path)
        if not batch:
            continue

        tarballs.append({
            "file": out_path.name,
            "bytes": out_path.stat().st_size,
            "files": len(batch),
            "sha256": _sha256(out_path),
            "members": [arc for _, arc in batch],
        })
        part += 1
    return tarballs


def _iter_graph(graph_path: Path):
    """Stream graph.jsonl row by row (it can be several GB; never read it whole)."""
    with graph_path.open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                yield json.loads(line)


def load_levels(graph_path: Path, only_paths: set[str] | None = None,
                rows=None) -> dict[int, list[dict]]:
    """Group rows by depth; `rows` (already in memory) skips reading graph_path at all."""
    levels: dict[int, list[dict]] = defaultdict(list)
    for row in (rows if rows is not None else _iter_graph(graph_path)):
        if only_paths is not None and row["path"] not in only_paths and row["module"] not in only_paths:
            continue
        levels[int(row["depth"])].append(row)
    for rows in levels.values():
        rows.sort(key=lambda r: r["path"])
    return dict(sorted(levels.items()))


def pack_release(graph_path: Path, src_dir: Path, out_dir: Path, *,
                 build_dir: Path | None = None, only_paths: set[str] | None = None,
                 max_bytes: int = DEFAULT_MAX_BYTES, materialize_levels: bool = False,
                 extra_files: list[tuple[Path, str]] | None = None, rows=None) -> dict:
    """Create level-grouped source and .olean <50MB tarballs plus manifest.json.

    `rows`: graph rows (path, module, depth) already in memory; then graph_path is not re-read."""
    out_dir.mkdir(parents=True, exist_ok=True)
    tar_dir = out_dir / "tarballs"
    tar_dir.mkdir(parents=True, exist_ok=True)

    levels = load_levels(graph_path, only_paths=only_paths, rows=rows)
    manifest: dict = {
        "max_bytes": max_bytes,
        "levels": {},
        "extra_tarballs": [],
        "total_src_tarballs": 0,
        "total_olean_tarballs": 0,
        "total_src_bytes": 0,
        "total_olean_bytes": 0,
        "all_under_limit": True,
        "oversized_skipped": [],
    }
    skipped = manifest["oversized_skipped"]

    if extra_files:
        extra_tars = pack_items_under_limit(extra_files, tar_dir, "ruleset_and_logs", max_bytes, skipped)
        manifest["extra_tarballs"] = extra_tars

    tracker = ProgressTracker("pack_tarballs", total=len(levels), interval_s=10.0, heartbeat_s=30.0)
    tracker.start(detail=f"levels={len(levels)} max_bytes={max_bytes}")
    try:
        for depth, rows in levels.items():
            lvl_name = f"level_{depth:03d}"
            src_items: list[tuple[Path, str]] = []
            by_arc: dict[str, str] = {}
            for row in rows:
                rel = row["path"]
                sp = src_dir / rel
                if not sp.is_file():
                    continue
                arc = f"{lvl_name}/{rel}"
                src_items.append((sp, arc))
                by_arc[arc] = rel
                if materialize_levels:
                    dst = out_dir / "levels" / lvl_name / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    if not dst.exists():
                        try:
                            os.link(sp, dst)
                        except OSError:
                            shutil.copy2(sp, dst)

            src_tars = pack_items_under_limit(src_items, tar_dir, f"{lvl_name}_src", max_bytes, skipped)
            olean_tars: list[dict] = []
            if build_dir is not None and build_dir.is_dir():
                for part_idx, star in enumerate(src_tars, 1):
                    ol_items: list[tuple[Path, str]] = []
                    for arc in star["members"]:
                        rel = by_arc[arc]
                        stem = rel[:-5]  # drop .lean
                        for ext in OLEAN_EXTS:
                            op = build_dir / (stem + ext)
                            if op.is_file():
                                ol_items.append((op, f"{lvl_name}/{stem}{ext}"))
                    if ol_items:
                        part_tars = pack_items_under_limit(
                            ol_items, tar_dir, f"{lvl_name}_src_part_{part_idx:03d}_oleans", max_bytes, skipped,
                        )
                        for pt in part_tars:
                            pt["source_tarball"] = star["file"]
                        olean_tars.extend(part_tars)

            manifest["levels"][lvl_name] = {
                "depth": depth,
                "files": len(src_items),
                "src_tarballs": src_tars,
                "olean_tarballs": olean_tars,
            }
            manifest["total_src_tarballs"] += len(src_tars)
            manifest["total_olean_tarballs"] += len(olean_tars)
            manifest["total_src_bytes"] += sum(t["bytes"] for t in src_tars)
            manifest["total_olean_bytes"] += sum(t["bytes"] for t in olean_tars)
            for t in src_tars + olean_tars:
                if t["bytes"] >= max_bytes:
                    manifest["all_under_limit"] = False
            tracker.step(1, item=lvl_name, extra=f"src_tars={len(src_tars)} ol_tars={len(olean_tars)}")
    finally:
        tracker.finish()

    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    log_line("pack_tarballs", f"DONE -> {out_dir} (src_tars={manifest['total_src_tarballs']}, "
             f"olean_tars={manifest['total_olean_tarballs']}, all_under_limit={manifest['all_under_limit']}, "
             f"oversized_skipped={len(skipped)})")
    return manifest


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--graph", type=Path, required=True, help="graph.jsonl from fp_step0_graph.py")
    ap.add_argument("--src", type=Path, required=True, help="Source tree root (migrated or original)")
    ap.add_argument("--build", type=Path, help="Optional .olean build tree root")
    ap.add_argument("--only", type=Path, help="Optional file list (.txt) to restrict modules")
    ap.add_argument("--out", type=Path, required=True, help="Release output directory")
    ap.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    ap.add_argument("--materialize-levels", action="store_true",
                    help="Also create on-disk levels/level_<DDD>/... hardlink/copy directory tree")
    args = ap.parse_args()

    only = None
    if args.only:
        only = {l.strip() for l in args.only.read_text(encoding="utf-8").splitlines() if l.strip()}
    manifest = pack_release(
        args.graph, args.src, args.out,
        build_dir=args.build, only_paths=only,
        max_bytes=args.max_bytes, materialize_levels=args.materialize_levels,
    )
    print(json.dumps({
        "out": str(args.out),
        "levels": len(manifest["levels"]),
        "total_src_tarballs": manifest["total_src_tarballs"],
        "total_olean_tarballs": manifest["total_olean_tarballs"],
        "all_under_limit": manifest["all_under_limit"],
        "oversized_skipped": len(manifest["oversized_skipped"]),
    }, indent=2))


if __name__ == "__main__":
    main()
