#!/usr/bin/env python3
"""Copy a Lean toolchain and its library .oleans (Mathlib & co.) to node-local disk.

Every `import Mathlib` maps ~5 GB of .olean files; on a network filesystem ($SCRATCH) that dominates
a check. stage_env() copies, once per node, the toolchain (minus sources and static libraries) and
every read-only LEAN_PATH directory to a local directory, and returns a lean binary and LEAN_PATH
pointing at the copies. Output directories (the run's own build dirs, still being written) stay
where they are. Concurrent jobs on one node share a copy: a lock file serializes the copy, a
`.ready` marker makes later jobs reuse it. A copy's name includes a fingerprint of its source (the
mtimes and sizes of the source directory's top-level entries), so after e.g. a new Mathlib cache
download the next job makes a fresh copy (and removes the stale one). Files are copied by
COPY_THREADS threads (a network filesystem serves parallel reads much faster than one stream).
Without enough free space nothing is staged.

    python3 scripts/lean_stage.py STAGE_DIR WORKSPACE      # stage one workspace by hand (prints paths)
"""
import concurrent.futures as cf
import fcntl
import hashlib
import os
import shutil
import subprocess
import sys
from pathlib import Path

from progress import log_line

# Not needed to run `lean` or to import modules: sources, static/import libraries, editor/build metadata.
SKIP_SUFFIXES = (".a", ".lib", ".ilean", ".hash", ".trace", ".c", ".log", ".lean", ".json")
SKIP_DIRS = {"src", ".git"}
SPACE_MARGIN = 1.15   # require this much more free space than the copy needs
COPY_THREADS = 32


def _wanted(name: str) -> bool:
    return not name.endswith(SKIP_SUFFIXES)


def _tree_size(src: Path) -> int:
    total = 0
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for f in files:
            if _wanted(f):
                p = os.path.join(root, f)
                if not os.path.islink(p):
                    total += os.path.getsize(p)
    return total


def _copy_tree(src: Path, dst: Path, threads: int = COPY_THREADS) -> None:
    jobs = []
    for root, dirs, files in os.walk(src):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        rel = os.path.relpath(root, src)
        out = dst / rel
        out.mkdir(parents=True, exist_ok=True)
        for f in files:
            if not _wanted(f):
                continue
            s, d = os.path.join(root, f), out / f
            if os.path.islink(s):
                os.symlink(os.readlink(s), d)
            else:
                jobs.append((s, d))
    with cf.ThreadPoolExecutor(max_workers=max(1, threads)) as ex:
        for fut in [ex.submit(shutil.copy2, s, d) for s, d in jobs]:
            fut.result()      # re-raise the first copy error


def _fingerprint(src: Path) -> str:
    """Cheap change marker of a source tree: mtime (and size) of the directory and its top-level entries."""
    h = hashlib.sha1()
    st = src.stat()
    h.update(f"{st.st_mtime_ns}".encode())
    with os.scandir(src) as it:
        for e in sorted(it, key=lambda e: e.name):
            try:
                es = e.stat(follow_symlinks=False)
            except OSError:
                continue
            h.update(f"|{e.name}:{es.st_mtime_ns}:{es.st_size if e.is_file(follow_symlinks=False) else 0}".encode())
    return h.hexdigest()[:10]


def _dst_for(src: Path, stage_root: Path) -> tuple[str, Path]:
    """(lock key, copy dir) of a resolved source dir."""
    key = hashlib.sha1(str(src).encode()).hexdigest()[:12]
    return key, stage_root / f"{key}-{_fingerprint(src)}-{src.name}"


def _fs_type(path: Path) -> str:
    """Filesystem type of the mount holding `path` (Linux /proc/mounts; '' elsewhere)."""
    best, fstype = "", ""
    try:
        with open("/proc/mounts") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 3 and str(path.resolve()).startswith(parts[1]) and len(parts[1]) > len(best):
                    best, fstype = parts[1], parts[2]
    except OSError:
        pass
    return fstype


def stage_dir(src: Path, stage_root: Path) -> Path:
    """Local copy of `src` under stage_root (created once per node; reused after that)."""
    src = src.resolve()
    key, dst = _dst_for(src, stage_root)
    if (dst / ".ready").is_file():
        return dst
    stage_root.mkdir(parents=True, exist_ok=True)
    with open(stage_root / f"{key}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)          # another job on this node may be copying it
        if (dst / ".ready").is_file():
            return dst
        tmp = dst.with_name(dst.name + ".partial")
        shutil.rmtree(tmp, ignore_errors=True)
        _copy_tree(src, tmp)
        shutil.rmtree(dst, ignore_errors=True)
        tmp.rename(dst)
        (dst / ".ready").write_text(str(src) + "\n")
        for old in stage_root.glob(f"{key}-*"):      # copies of an older state of the same source
            if old.is_dir() and old != dst:
                log_line("lean_stage", f"removing stale copy {old.name}")
                shutil.rmtree(old, ignore_errors=True)
    return dst


def stage_env(lean_bin: str, env: dict, stage_root: Path, *, keep: list[str] = (),
              cwd: Path | None = None) -> tuple[str, dict]:
    """(lean_bin, env) with the toolchain and read-only LEAN_PATH entries copied under stage_root.

    keep: LEAN_PATH entries to leave in place (directories the run writes into); cwd: the Lake
    workspace (used if lean_bin is elan's launcher). Returns the inputs
    unchanged, with a log line saying why, if staging is not possible."""
    stage_root = Path(stage_root)
    bin_path = Path(lean_bin).resolve()
    toolchain = bin_path.parent.parent
    if not (toolchain / "lib" / "lean" / "Init.olean").is_file():
        # `lean` may be elan's launcher (~/.elan/bin/lean): ask it for the real toolchain.
        try:
            # cwd = the Lake workspace, so elan picks its lean-toolchain, not the default toolchain
            prefix = subprocess.run([lean_bin, "--print-prefix"], env=env, capture_output=True, text=True,
                                    timeout=120, cwd=str(cwd) if cwd else None).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            prefix = ""
        if prefix and (Path(prefix) / "bin" / "lean").is_file():
            toolchain, bin_path = Path(prefix).resolve(), Path(prefix).resolve() / "bin" / "lean"
    if not (toolchain / "lib" / "lean" / "Init.olean").is_file():
        log_line("lean_stage", f"not staging: {bin_path} is not inside a toolchain (no lib/lean/Init.olean)")
        return lean_bin, env
    keep_set = {str(Path(k).resolve()) for k in keep}
    entries = [e for e in env.get("LEAN_PATH", "").split(os.pathsep) if e]
    to_stage = [Path(e) for e in entries if Path(e).is_dir() and str(Path(e).resolve()) not in keep_set]

    need = 0
    for d in [toolchain, *to_stage]:
        if not (_dst_for(d.resolve(), stage_root)[1] / ".ready").is_file():
            need += _tree_size(d)
    probe = stage_root if stage_root.exists() else stage_root.parent
    while not probe.exists():
        probe = probe.parent
    free = shutil.disk_usage(probe).free
    if _fs_type(probe) == "tmpfs":
        log_line("lean_stage", f"note: {probe} is tmpfs (RAM): the copy counts against the job's memory")
    if need * SPACE_MARGIN > free:
        log_line("lean_stage", f"not staging: needs {need / 1e9:.1f} GB, {free / 1e9:.1f} GB free in {probe}")
        return lean_bin, env

    if need:
        log_line("lean_stage", f"staging {need / 1e9:.1f} GB (toolchain + {len(to_stage)} library dirs) to {stage_root}")
    else:
        log_line("lean_stage", f"reusing the copy in {stage_root} (toolchain + {len(to_stage)} library dirs)")
    local_tc = stage_dir(toolchain, stage_root)
    mapping = {str(Path(d).resolve()): str(stage_dir(d, stage_root)) for d in to_stage}
    new_lp = [mapping.get(str(Path(e).resolve()), e) if Path(e).is_dir() else e for e in entries]
    # LEAN_SYSROOT: the worker finds Lean's own library via findSysroot, which otherwise runs `lean
    # --print-prefix` from PATH (elan's launcher -> the original toolchain on the network filesystem).
    out_env = dict(env, LEAN_PATH=os.pathsep.join(new_lp), LEAN_SYSROOT=str(local_tc))
    new_bin = str(local_tc / bin_path.relative_to(toolchain))
    log_line("lean_stage", f"using {new_bin}")
    return new_bin, out_env


def main() -> int:
    if len(sys.argv) != 3:
        print(__doc__)
        return 2
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import lean_worker_pool
    lean, env = lean_worker_pool.resolve_lean_env(Path(sys.argv[2]))
    lean, env = stage_env(lean, env, Path(sys.argv[1]), cwd=Path(sys.argv[2]))
    print(lean)
    print(env["LEAN_PATH"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
