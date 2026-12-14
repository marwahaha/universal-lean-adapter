// LD_PRELOAD shim: serve .olean/.ir mmaps from a few pack files instead of one file per module.
//
// Lean mmaps every imported .olean (and .olean.server/.private, .ir, .ir.sig) and keeps the
// mapping, so each imported module pins a kernel `struct file`: ~22k per process for a slice of
// Mathlib, while Empire AI grace nodes cap the whole node at fs.file-max=131072. Every mapping of
// the same open file shares one `struct file`, so here the bytes are mapped from a pack
// (scripts/olean_pack.py concatenates the read-only toolchain + Mathlib files, 64 KiB-aligned)
// opened once per process: ~1 file per pack, page cache shared across processes as before.
// Files not in a pack (corpus modules being built) are copied into anonymous memory instead.
// A pack entry is used only while the file still has the size, mtime, device and inode recorded in
// the index, so a rebuilt .olean is never served stale; an index without the "#olean-pack-idx 2"
// header (older format) is ignored and every file is read from disk.
//
//   gcc -O2 -shared -fPIC -o olean_pack.so olean_pack.c -ldl -lpthread
//   LM_OLEAN_PACKS=/a/v4.33.1.pack:/b/v4.34.0.pack LD_PRELOAD=$PWD/olean_pack.so lean ...
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <unistd.h>

typedef struct { const char *path; off_t off; off_t size; int fd; long long mtime_ns; unsigned long long dev, ino; } entry;

#define IDX_HEADER "#olean-pack-idx 2"

#ifdef __APPLE__
#define ST_MTIME_NS(st) ((long long)(st).st_mtimespec.tv_sec * 1000000000LL + (st).st_mtimespec.tv_nsec)
#else
#define ST_MTIME_NS(st) ((long long)(st).st_mtim.tv_sec * 1000000000LL + (st).st_mtim.tv_nsec)
#endif

static void *(*real_mmap)(void *, size_t, int, int, int, off_t);
static entry *ents; static size_t nents;
static pthread_once_t once = PTHREAD_ONCE_INIT;

static int cmp(const void *a, const void *b) { return strcmp(((const entry *)a)->path, ((const entry *)b)->path); }

static void load_pack(const char *pack) {
    char idx[4096];
    snprintf(idx, sizeof idx, "%s.idx", pack);
    int fd = open(pack, O_RDONLY | O_CLOEXEC);
    FILE *f = fopen(idx, "re");
    if (fd < 0 || !f) { if (fd >= 0) close(fd); if (f) fclose(f); return; }
    char *line = NULL; size_t cap = 0; ssize_t n;
    static size_t alloc;
    size_t first = nents;
    n = getline(&line, &cap, f);
    if (n <= 0 || strncmp(line, IDX_HEADER, strlen(IDX_HEADER)) != 0 || (line[strlen(IDX_HEADER)] != '\n' && line[strlen(IDX_HEADER)] != 0)) {
        free(line); fclose(f); close(fd); return;   // unknown/old format: don't use this pack
    }
    while ((n = getline(&line, &cap, f)) > 0) {
        long long off, size, mtime; unsigned long long dev, ino; char *p;
        if (line[n - 1] == '\n') line[n - 1] = 0;
        off = strtoll(line, &p, 10); if (*p != '\t') continue;
        size = strtoll(p + 1, &p, 10); if (*p != '\t') continue;
        mtime = strtoll(p + 1, &p, 10); if (*p != '\t') continue;
        dev = strtoull(p + 1, &p, 10); if (*p != '\t') continue;
        ino = strtoull(p + 1, &p, 10); if (*p != '\t') continue;
        if (nents == alloc) {
            entry *grown = realloc(ents, (alloc ? 2 * alloc : 65536) * sizeof *ents);
            if (!grown) break;
            ents = grown; alloc = alloc ? 2 * alloc : 65536;
        }
        ents[nents++] = (entry){strdup(p + 1), off, size, fd, mtime, dev, ino};
    }
    free(line); fclose(f);
    if (nents == first) close(fd);
}

static void init(void) {
    real_mmap = dlsym(RTLD_NEXT, "mmap");
    const char *s = getenv("LM_OLEAN_PACKS");
    if (!s) return;
    char *all = strdup(s), *save = NULL;
    for (char *p = strtok_r(all, ":", &save); p; p = strtok_r(NULL, ":", &save)) load_pack(p);
    free(all);
    qsort(ents, nents, sizeof *ents, cmp);
}

static int fd_path(int fd, char *path, size_t cap) {
    char link[64];
    snprintf(link, sizeof link, "/proc/self/fd/%d", fd);
    ssize_t n = readlink(link, path, cap - 1);
    if (n <= 0) return 0;
    path[n] = 0;
    return strstr(path, ".olean") || strstr(path, ".ir");
}

void *mmap(void *addr, size_t len, int prot, int flags, int fd, off_t off) {
    pthread_once(&once, init);
    char path[4096];
    if (fd < 0 || !(flags & MAP_PRIVATE) || off != 0 || !fd_path(fd, path, sizeof path))
        return real_mmap(addr, len, prot, flags, fd, off);
    entry key = {path, 0, 0, -1, 0, 0, 0};
    entry *e = nents ? bsearch(&key, ents, nents, sizeof *ents, cmp) : NULL;
    struct stat st;
    if (e && fstat(fd, &st) == 0 && st.st_size == e->size && (off_t)len <= e->size &&
        ST_MTIME_NS(st) == e->mtime_ns && (unsigned long long)st.st_dev == e->dev &&
        (unsigned long long)st.st_ino == e->ino)
        return real_mmap(addr, len, prot, flags, e->fd, e->off);
    void *p = real_mmap(addr, len, prot | PROT_WRITE, flags | MAP_ANONYMOUS, -1, 0);
    if (p == MAP_FAILED) return p;
    size_t done = 0;
    while (done < len) {
        ssize_t r = pread(fd, (char *)p + done, len - done, (off_t)done);
        if (r < 0 && errno == EINTR) continue;
        if (r <= 0) break;
        done += (size_t)r;
    }
    if (!(prot & PROT_WRITE)) mprotect(p, len, prot);
    return p;
}

void *mmap64(void *addr, size_t len, int prot, int flags, int fd, off_t off) __attribute__((alias("mmap")));
