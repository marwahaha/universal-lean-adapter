#!/usr/bin/env python3
"""Read and selectively extract files from a SquashFS (.sqsh) archive without unpacking it.

Supports two backends automatically:
1. `PySquashfsImage` (pure Python in-memory reading of headers/files, zero disk extraction).
2. `unsquashfs` CLI (lists entries without unpacking; selectively extracts only requested files).

For maximum speed on NYU HPC Singularity, mounting via `--bind data.sqsh:/dataset:image-src=/`
exposes the .sqsh as a normal directory and avoids user-space parsing altogether.
"""
import os
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

SQSH_SUFFIXES = (".sqsh", ".sqf", ".squashfs", ".sfs")
DEFAULT_TARGETS = ("Definitions", "Theorems", "Solutions")
PREFIX_CANDIDATES = ("0df444a", "envs/0df444a")


def is_squashfs_path(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() in SQSH_SUFFIXES


def resolve_corpus_dir(root: Path, targets: tuple[str, ...] = ("Definitions", "Theorems", "Solutions")) -> Path:
    """Resolve corpus root whether targets live at root, 0df444a/, or envs/0df444a/."""
    for cand in (root, root / "0df444a", root / "envs" / "0df444a"):
        if any((cand / t).is_dir() for t in targets):
            return cand
    # Generic fallback (e.g. envs_0df444a/, formalpedia/envs/0df444a/): shallowest dir (<= 3 levels) holding a target.
    level = [root]
    for _ in range(3):
        nxt = []
        for d in level:
            try:
                subs = sorted(c for c in d.iterdir() if c.is_dir() and not c.name.startswith("."))
            except OSError:
                continue
            for c in subs:
                if any((c / t).is_dir() for t in targets):
                    return c
            nxt.extend(subs)
        level = nxt
    return root


def _norm_prefix(prefix: str) -> str:
    return prefix.strip("/")


class SquashFSArchive:
    """Zero-unpack reader and selective batch extractor for .sqsh files."""

    def __init__(self, sqsh_path: Path, prefix: str = "", targets: tuple[str, ...] = DEFAULT_TARGETS):
        self.sqsh_path = sqsh_path.resolve()
        self.prefix = _norm_prefix(prefix)
        self.targets = tuple(targets)
        # An explicit prefix disables auto-detection; otherwise detect lazily before the first lookup.
        self._prefix_resolved = bool(self.prefix)
        self._lock = threading.Lock()
        self._prefix_lock = threading.Lock()
        self._py_img = None
        self._py_index: dict[str, object] | None = None
        try:
            from PySquashfsImage import SquashFsImage  # type: ignore
            self._py_img = SquashFsImage.from_file(str(self.sqsh_path))
        except ImportError:
            self._py_img = None

    @property
    def backend(self) -> str:
        return "pysquashfs" if self._py_img is not None else "unsquashfs"

    def close(self):
        if self._py_img is not None:
            try:
                self._py_img.close()
            except Exception:
                pass
            self._py_img = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def _strip_prefix(self, archive_path: str) -> str | None:
        clean = archive_path.lstrip("./")
        if not self.prefix:
            return clean
        pre = self.prefix + "/"
        if clean.startswith(pre):
            return clean[len(pre):]
        return None

    def _full_archive_path(self, rel_path: str) -> str:
        rel = rel_path.lstrip("/")
        return f"{self.prefix}/{rel}" if self.prefix else rel

    def _ensure_py_index(self):
        if self._py_index is not None:
            return
        idx = {}
        for item in self._py_img.root.find_all():
            if item.is_dir():
                continue
            p = item.path.lstrip("/")
            idx[p] = item
        self._py_index = idx

    def _raw_lean_entries(self) -> list[tuple[str, int]]:
        """Return [(archive_path, byte_size)] for every .lean file in the archive (no prefix stripping)."""
        raw_entries: list[tuple[str, int]] = []
        if self._py_img is not None:
            with self._lock:
                self._ensure_py_index()
            assert self._py_index is not None
            for full_p, item in self._py_index.items():
                clean = full_p.lstrip("./")
                if clean.endswith(".lean"):
                    raw_entries.append((clean, int(getattr(item, "size", 0))))
            return raw_entries
        if not shutil.which("unsquashfs"):
            raise RuntimeError(
                "Neither PySquashfsImage nor `unsquashfs` is available to read "
                f"{self.sqsh_path}. Mount the .sqsh with Singularity (--bind ...:image-src=/) "
                "or install PySquashfsImage / squashfs-tools."
            )
        proc = subprocess.run(
            ["unsquashfs", "-ll", "-n", str(self.sqsh_path)],
            capture_output=True, text=True, check=True,
        )
        for line in proc.stdout.splitlines():
            parts = line.split(None, 5)
            if len(parts) < 6 or not parts[0].startswith("-"):
                continue
            size = int(parts[2]) if parts[2].isdigit() else 0
            raw_path = parts[5].split(" -> ", 1)[0].lstrip("/")
            if raw_path.startswith("squashfs-root/"):
                raw_path = raw_path[len("squashfs-root/"):]
            if raw_path.endswith(".lean"):
                raw_entries.append((raw_path.lstrip("./"), size))
        return raw_entries

    def _detect_prefix(self, raw_entries: list[tuple[str, int]], targets: tuple[str, ...]):
        """Auto-detect a common wrapper prefix (0df444a/, envs/0df444a/) if none was given."""
        if self.prefix or any(p.split("/", 1)[0] in targets for p, _ in raw_entries):
            return
        for cand in PREFIX_CANDIDATES:
            pre = cand + "/"
            if any(p.startswith(pre) and p[len(pre):].split("/", 1)[0] in targets for p, _ in raw_entries):
                self.prefix = cand
                return
        # Generic fallback (e.g. envs_0df444a/): the shortest wrapper whose child is a target dir.
        found = set()
        for p, _ in raw_entries:
            parts = p.split("/")
            for i in range(1, min(len(parts) - 1, 4)):
                if parts[i] in targets:
                    found.add("/".join(parts[:i]))
                    break
        if found:
            self.prefix = min(found, key=lambda c: (c.count("/"), c))

    def _ensure_prefix(self, raw_entries: list[tuple[str, int]] | None = None,
                       targets: tuple[str, ...] | None = None):
        """Resolve the archive prefix once, before any per-file lookup or extraction."""
        if self._prefix_resolved:
            return
        with self._prefix_lock:
            if self._prefix_resolved:
                return
            entries = raw_entries if raw_entries is not None else self._raw_lean_entries()
            self._detect_prefix(entries, targets or self.targets)
            self._prefix_resolved = True

    def list_lean_files(self, targets: tuple[str, ...]) -> list[tuple[str, str, int]]:
        """Return [(module, rel_path, byte_size)] for .lean files under `targets` without unpacking."""
        raw_entries = self._raw_lean_entries()
        self._ensure_prefix(raw_entries, tuple(targets))

        out: list[tuple[str, str, int]] = []
        for clean, size in raw_entries:
            rel = self._strip_prefix(clean)
            if not rel or rel.split("/", 1)[0] not in targets:
                continue
            out.append((rel[:-5].replace("/", "."), rel, size))
        out.sort(key=lambda item: item[0])
        return out

    def read_bytes(self, rel_path: str) -> bytes:
        """Read a single file's bytes from the .sqsh without extracting the archive."""
        self._ensure_prefix()
        arc_path = self._full_archive_path(rel_path)
        if self._py_img is not None:
            with self._lock:
                self._ensure_py_index()
                assert self._py_index is not None
                item = self._py_index.get(arc_path)
                if item is None:
                    raise FileNotFoundError(f"{arc_path} not found in {self.sqsh_path}")
                return item.read_bytes()
        proc = subprocess.run(
            ["unsquashfs", "-cat", str(self.sqsh_path), arc_path],
            capture_output=True, check=True,
        )
        return proc.stdout

    def read_text(self, rel_path: str) -> str:
        return self.read_bytes(rel_path).decode("utf-8", errors="replace")

    def extract_subset(self, rel_paths: list[str], dest_root: Path) -> Path:
        """Selectively extract ONLY `rel_paths` into `dest_root` (preserving rel_paths under dest_root)."""
        dest_root.mkdir(parents=True, exist_ok=True)
        if not rel_paths:
            return dest_root
        self._ensure_prefix()
        if self._py_img is not None:
            self._ensure_py_index()
            assert self._py_index is not None
            for rel in rel_paths:
                arc_path = self._full_archive_path(rel)
                item = self._py_index.get(arc_path)
                if item is None:
                    continue
                out_file = dest_root / rel
                out_file.parent.mkdir(parents=True, exist_ok=True)
                out_file.write_bytes(item.read_bytes())
            return dest_root

        # unsquashfs selective extract via -ef file list
        with tempfile.TemporaryDirectory(prefix="sqsh-ext-") as tmp:
            tmp_dir = Path(tmp)
            elist = tmp_dir / "files.txt"
            arc_paths = [self._full_archive_path(r) for r in rel_paths]
            elist.write_text("\n".join(arc_paths) + "\n", encoding="utf-8")
            extract_dir = tmp_dir / "root"
            subprocess.run(
                ["unsquashfs", "-f", "-n", "-d", str(extract_dir), "-ef", str(elist), str(self.sqsh_path)],
                check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
            )
            src_base = extract_dir / self.prefix if self.prefix else extract_dir
            for rel in rel_paths:
                sp = src_base / rel
                if sp.is_file():
                    dp = dest_root / rel
                    dp.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(sp), str(dp))
        return dest_root
