#!/usr/bin/env python3
"""Concatenate the .olean/.ir files under DIRS into one 64 KiB-aligned pack for shim/olean_pack.c.

  scripts/olean_pack.py OUT.pack DIR... -> OUT.pack + OUT.pack.idx, sorted by path
  scripts/olean_pack.py --split N OUT.pack -> OUT.pack.d/{0..N-1}.pack(.idx), files dealt round-robin

The index starts with the line IDX_HEADER, then one "offset<TAB>size<TAB>mtime_ns<TAB>dev<TAB>ino<TAB>realpath"
line per file. The shim serves a file from the pack only if size, mtime, device and inode of the
file being mapped all still match; an index without the header (older format) is ignored by the
shim, which then maps the real files.

Split packs because every process maps ~20k ranges of the pack: with ~120 processes on one file,
the kernel serializes all those mappings on that file's i_mmap lock (grace builds ran at ~60% sys).
"""
import contextlib, fcntl, os, sys

ALIGN = 1 << 16
EXTS = (".olean", ".olean.server", ".olean.private", ".ir", ".ir.sig")
IDX_HEADER = "#olean-pack-idx 2"
NO_STAT = ("0", "0", "0")   # never matches a real file: the shim falls through to it


def stat_fields(st):
    return (str(st.st_mtime_ns), str(st.st_dev), str(st.st_ino))


def read_idx(path):
    """[(offset, size, mtime_ns, dev, ino, realpath)] of a pack index (all str)."""
    with open(path) as f:
        if f.readline().rstrip("\n") != IDX_HEADER:
            sys.exit(f"{path}: old or unknown pack index format; rebuild it with scripts/olean_pack.py")
        return [tuple(l.rstrip("\n").split("\t", 5)) for l in f if l.strip()]


def write_idx(path, rows):
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w") as f:
        f.write(IDX_HEADER + "\n")
        f.writelines("\t".join(r) + "\n" for r in rows)
    os.replace(tmp, path)


@contextlib.contextmanager
def locked(path):
    """Exclusive flock on path + ".lock", so concurrent jobs on a node don't race on shared output."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path + ".lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def split(n, pack):
    d = pack + ".d"
    if os.path.exists(os.path.join(d, ".ready")):
        return
    with locked(d):
        if os.path.exists(os.path.join(d, ".ready")):   # another job finished it while we waited
            return
        os.makedirs(d, exist_ok=True)
        ents = read_idx(pack + ".idx")
        with open(pack, "rb") as r:
            for k in range(n):
                idx, off = [], 0
                with open(f"{d}/{k}.pack", "wb") as w:
                    for o, size, *st, p in ents[k::n]:
                        r.seek(int(o))
                        data = r.read(int(size))
                        w.write(data + b"\0" * (-len(data) % ALIGN))
                        idx.append((str(off), size, *st, p))
                        off += len(data) + (-len(data) % ALIGN)
                write_idx(f"{d}/{k}.pack.idx", idx)
        open(os.path.join(d, ".ready"), "w").close()
    print(f"{d}: {len(ents)} files in {n} packs", file=sys.stderr)


def main():
    if sys.argv[1] == "--split":
        return split(int(sys.argv[2]), sys.argv[3])
    out, dirs = sys.argv[1], sys.argv[2:]
    files = sorted({os.path.realpath(os.path.join(r, f)) for d in dirs for r, _, fs in os.walk(d, followlinks=True)
                    for f in fs if f.endswith(EXTS)}, key=os.fsencode)
    idx, off = [], 0
    with open(out + ".tmp", "wb") as w:
        for p in files:
            with open(p, "rb") as r:
                st = os.fstat(r.fileno())
                data = r.read()
                changed = stat_fields(os.fstat(r.fileno())) != stat_fields(st) or len(data) != st.st_size
            w.write(data)
            pad = -len(data) % ALIGN
            w.write(b"\0" * pad)
            idx.append((str(off), str(len(data)), *(NO_STAT if changed else stat_fields(st)), p))
            off += len(data) + pad
    write_idx(out + ".idx.tmp", idx)
    os.replace(out + ".tmp", out); os.replace(out + ".idx.tmp", out + ".idx")
    print(f"{out}: {len(files)} files, {off / 1e9:.1f} GB", file=sys.stderr)


if __name__ == "__main__":
    main()
