#!/usr/bin/env python3
"""Node-local copy of a Lean toolchain, so lean opens its ~12k toolchain files on NVMe, not NFS.

The .olean/.ir bytes come from the workspace pack (scripts/olean_pack.py, already on local disk);
only bin/ and the shared libraries are copied from NFS. The pack index is then pointed at the
local paths so shim/olean_pack.c keeps serving them from the pack.
  scripts/local_toolchain.py NFS_TOOLCHAIN LOCAL_TOOLCHAIN WS/olean.pack
"""
import os
import shutil
import sys

from olean_pack import EXTS, NO_STAT, locked, read_idx, stat_fields, write_idx

SKIP = EXTS + (".a", ".ilean", ".hash")


def main():
    src, dst, pack = sys.argv[1:4]
    # realpath: the shim looks files up by the resolved path of the fd being mapped
    src, dst = os.path.realpath(src), os.path.realpath(dst)
    idx = pack + ".idx"
    with locked(dst):   # two jobs on one node may stage the same toolchain at once
        stage(src, dst, pack, idx)


def stage(src, dst, pack, idx):
    entries = read_idx(idx)
    if not os.path.exists(os.path.join(dst, ".ready")):
        tmp = dst + ".tmp"
        shutil.rmtree(tmp, ignore_errors=True)
        for root, dirs, files in os.walk(src):
            rel = os.path.relpath(root, src)
            if rel == "src":
                dirs[:] = []
                continue
            os.makedirs(os.path.join(tmp, rel), exist_ok=True)
            for f in files:
                s, d = os.path.join(root, f), os.path.join(tmp, rel, f)
                if os.path.islink(s):
                    os.symlink(os.readlink(s), d)
                elif not f.endswith(SKIP):
                    shutil.copyfile(s, d)
                    os.chmod(d, os.stat(s).st_mode & 0o777)
        n = 0
        with open(pack, "rb") as p:
            for off, size, *_, path in entries:
                for pre in (src, dst):
                    if path.startswith(pre + "/"):
                        d = os.path.join(tmp, path[len(pre) + 1:])
                        os.makedirs(os.path.dirname(d), exist_ok=True)
                        p.seek(int(off))
                        with open(d, "wb") as o:
                            o.write(p.read(int(size)))
                        n += 1
        if not n:
            sys.exit(f"no {src} files in {idx}")
        shutil.rmtree(dst, ignore_errors=True)
        os.rename(tmp, dst)
        open(os.path.join(dst, ".ready"), "w").close()
        print(f"{dst}: {n} files from pack", file=sys.stderr)
    rows = []
    for off, size, *st, path in entries:
        if path.startswith(src + "/"):
            path = dst + path[len(src):]
        if path.startswith(dst + "/"):
            try:   # the local copy is a different file: record its own mtime/dev/inode
                st = list(stat_fields(os.stat(path)))
            except OSError:
                st = list(NO_STAT)
        rows.append((off, size, *st, path))
    if rows != [tuple(e) for e in entries]:
        write_idx(idx, rows)

if __name__ == "__main__":
    main()
