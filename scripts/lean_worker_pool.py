#!/usr/bin/env python3
"""Persistent Lean 4 worker pool for fast repeated compilation checks.

Keeps N `lean --run lean/PersistentWorker.lean` processes warm in the background,
routes files by import-header hash to preserve in-memory Mathlib `.olean` caches,
and automatically respawns any worker that crashes or times out.
"""
import json
import os
import queue
import re
import subprocess
import threading
import time
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
WORKER_LEAN = REPO / "lean" / "PersistentWorker.lean"
MAX_STRAY_LINES = 64   # non-response stdout lines tolerated per request before the worker is respawned
IMPORT_RE = re.compile(r"^\s*(?:(?:public|private)\s+)?(?:meta\s+)?import\s+(?:all\s+)?(\S+)")


def import_header_key(text: str) -> str:
    """Extract normalized leading import lines outside comments for worker affinity routing."""
    imports = []
    in_comment = False
    for line in text.splitlines():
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
            break
        imports.append(m.group(1))
    return "\n".join(imports)


def resolve_lean_env(ws: Path, extra_lean_path: str = "", *, read_only_workspace: bool = False) -> tuple[str, dict]:
    """Resolve (lean_bin, env_dict) once for a Lake workspace."""
    env = dict(os.environ)
    if read_only_workspace:
        origin, version = (ws / "lean-toolchain").read_text().strip().split(":", 1)
        elan = Path(env.get("ELAN_HOME", Path.home() / ".elan"))
        lean = str(elan / "toolchains" / (origin.replace("/", "--") + "---" + version) / "bin" / "lean")
        libraries = sorted((ws / ".lake" / "packages").glob("*/.lake/build/lib/lean"))
        lp = os.pathsep.join(map(str, libraries))
    else:
        lake = str(Path(env.get("ELAN_HOME", Path.home() / ".elan")) / "bin" / "lake")
        if not Path(lake).is_file():
            lake = "lake"
        lean, lp = subprocess.check_output(
            [lake, "env", "sh", "-ec", 'command -v lean; printf "%s\\n" "$LEAN_PATH"'],
            cwd=str(ws), text=True,
        ).splitlines()
    if extra_lean_path:
        lp = f"{extra_lean_path}{os.pathsep}{lp}" if lp else extra_lean_path
    env["LEAN_PATH"] = lp
    return lean, env


# Lean's error when a process goes over its `-M` memory cap.
MEMORY_LIMIT_MSG = "excessive memory consumption"
# `-M` is checked against the worker's resident memory, which includes the mapped .oleans of every cached
# import environment. Before a file, a worker is restarted if it is past this share of its cap: a lower
# share when the file needs a different import header (a second environment would be loaded), a higher
# one when the loaded environment is reused. So files are not failed for what earlier files loaded, and
# a worker is not restarted (re-importing Mathlib) for every file.
RECYCLE_NEW_HEADER = 0.5
RECYCLE_SAME_HEADER = 0.85


def _rss_mb(pid: int) -> float | None:
    """Resident memory of a process in MB (Linux /proc; None elsewhere)."""
    try:
        with open(f"/proc/{pid}/status") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024.0
    except (OSError, ValueError, IndexError):
        pass
    return None


def _hit_memory_cap(d: dict) -> bool:
    return any(MEMORY_LIMIT_MSG in str(e) for e in d.get("errors") or [])


class _WorkerSlot:
    """Single persistent Lean subprocess with synchronized request/response and timeout respawn."""

    def __init__(self, lean_bin: str, ws: Path, env: dict, lean_args: tuple[str, ...] = ()):
        self.lean_bin = lean_bin
        self.lean_args = tuple(lean_args)
        self.memory_mb = 0
        if "-M" in self.lean_args:
            self.memory_mb = int(self.lean_args[self.lean_args.index("-M") + 1])
        self._served = 0              # requests answered by the current process
        self.recycled = 0             # restarts because the process neared its memory cap
        self.memory_retries = 0       # files re-run on a fresh worker after a memory-cap hit
        self.ws = ws
        self.env = env
        self.lock = threading.Lock()
        self.last_header: str | None = None
        self._proc: subprocess.Popen | None = None
        self._lines: queue.Queue[str | None] = queue.Queue()
        self._reader: threading.Thread | None = None
        self._stderr_tail: list[str] = []
        self._next_id = 0

    def _spawn(self):
        self._served = 0
        self._lines = queue.Queue()
        self._stderr_tail = []
        self._proc = subprocess.Popen(
            [self.lean_bin, *self.lean_args, "--run", str(WORKER_LEAN)],
            cwd=str(self.ws),
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        proc = self._proc
        q = self._lines
        err_tail = self._stderr_tail

        def _pump_out():
            try:
                assert proc.stdout is not None
                for line in proc.stdout:
                    q.put(line)
            finally:
                q.put(None)

        def _pump_err():
            try:
                assert proc.stderr is not None
                for line in proc.stderr:
                    err_tail.append(line.rstrip())
                    if len(err_tail) > 20:
                        del err_tail[0]
            except OSError:
                pass

        self._reader = threading.Thread(target=_pump_out, daemon=True)
        self._reader.start()
        threading.Thread(target=_pump_err, daemon=True).start()

    def _kill(self):
        if self._proc is not None:
            try:
                self._proc.kill()
            except OSError:
                pass
            try:
                self._proc.wait(timeout=5)
            except Exception:
                pass
            self._proc = None
        self.last_header = None

    def check_detailed(self, module: str, text: str, header_key: str, *,
                       timeout: float = 900, reset_cache: bool = False, olean: str | None = None) -> dict:
        with self.lock:
            if self.memory_mb and self._served and self._proc is not None and self._proc.poll() is None:
                rss = _rss_mb(self._proc.pid)
                share = RECYCLE_SAME_HEADER if header_key == self.last_header else RECYCLE_NEW_HEADER
                if rss is not None and rss > share * self.memory_mb:
                    self.recycled += 1
                    self._kill()
            fresh = self._proc is None or self._proc.poll() is not None or self._served == 0
            d = self._request(module, text, header_key, timeout=timeout, reset_cache=reset_cache, olean=olean)
            if self.memory_mb and not fresh and _hit_memory_cap(d):
                # Likely memory held for earlier files (the failed process was killed): only a cap hit
                # on a fresh worker means the file itself needs more.
                self.memory_retries += 1
                d2 = self._request(module, text, header_key, timeout=timeout, reset_cache=reset_cache, olean=olean)
                d2["lean_calls"] += d["lean_calls"]
                d2["kernel_wall_s"] = round(d2["kernel_wall_s"] + d["kernel_wall_s"], 3)
                d2["memory_retry"] = True
                d = d2
            return d

    def _request(self, module: str, text: str, header_key: str, *,
                 timeout: float = 900, reset_cache: bool = False, olean: str | None = None) -> dict:
        """One request to the worker process; the caller holds self.lock."""
        if self._proc is None or self._proc.poll() is not None:
            self._spawn()
        t0 = time.monotonic()
        self._next_id += 1
        req_id = self._next_id
        req = {"id": req_id, "module": module, "text": text, "reset_cache": reset_cache}
        if olean:
            req["olean"] = str(olean)   # worker writes the .olean itself when the file checks clean
        payload = json.dumps(req, ensure_ascii=False)
        try:
            assert self._proc is not None and self._proc.stdin is not None
            self._proc.stdin.write(payload + "\n")
            self._proc.stdin.flush()
            resp, strays = None, 0
            stray_tail: list[str] = []      # e.g. `lean --run` printing why the worker failed to start
            while True:
                raw = self._lines.get(timeout=max(0.0, t0 + timeout - time.monotonic()))
                if raw is None:
                    break
                resp = self._match(raw, req_id, module)
                if resp is not None:
                    break
                # stray stdout (e.g. IO output of the checked file) or a stale response:
                # skip it rather than shift every later response by one
                strays += 1
                stray_tail = (stray_tail + [raw.strip()[:300]])[-3:]
                if strays > MAX_STRAY_LINES:
                    self._kill()
                    return {"ok": False, "errors": [f"worker protocol desync: {raw[:200]}"],
                            "kernel_wall_s": round(time.monotonic() - t0, 3),
                            "lean_calls": 1, "cache_hit": False, "heartbeats": 0}
        except queue.Empty:
            elapsed = round(time.monotonic() - t0, 3)
            self._kill()
            return {"ok": False, "errors": ["timeout"], "kernel_wall_s": elapsed,
                    "lean_calls": 1, "cache_hit": False, "heartbeats": 0}
        except (OSError, BrokenPipeError):
            elapsed = round(time.monotonic() - t0, 3)
            tail = " | ".join(self._stderr_tail[-5:])
            self._kill()
            msg = f"worker crashed: {tail}" if tail else "worker crashed"
            return {"ok": False, "errors": [msg[:500]], "kernel_wall_s": elapsed,
                    "lean_calls": 1, "cache_hit": False, "heartbeats": 0}

        elapsed = round(time.monotonic() - t0, 3)
        if raw is None:
            tail = " | ".join([*stray_tail, *self._stderr_tail[-5:]])
            self._kill()
            msg = f"worker exited unexpectedly: {tail}" if tail else "worker exited unexpectedly"
            return {"ok": False, "errors": [msg[:500]], "kernel_wall_s": elapsed,
                    "lean_calls": 1, "cache_hit": False, "heartbeats": 0}

        self.last_header = header_key
        self._served += 1
        ok = resp.get("status") == "ok" and not resp.get("errors")
        errs = [str(e)[:500] for e in resp.get("errors", [])]
        if any(MEMORY_LIMIT_MSG in e for e in errs):
            # Over the `-M` cap. The process keeps that memory, so every later file would fail the
            # same way: restart the worker (the next request spawns a fresh one).
            self._kill()
        return {
            "ok": ok,
            "errors": errs,
            "kernel_wall_s": elapsed,
            "lean_calls": 1,
            "cache_hit": bool(resp.get("cache_hit")),
            "heartbeats": int(resp.get("heartbeats", 0)),
            **({"olean_written": bool(resp.get("olean_written")), "olean_error": resp.get("olean_error")}
               if olean else {}),
        }

    @staticmethod
    def _match(raw: str, req_id: int, module: str) -> dict | None:
        """The response for request req_id, or None for any other line. Workers echo the request
        `id`; a response without one (older worker) is matched by its echoed `module`."""
        try:
            resp = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if not isinstance(resp, dict) or "status" not in resp:
            return None
        if "id" in resp:
            return resp if resp["id"] == req_id else None
        return resp if resp.get("module") == module else None

    def check(self, module: str, text: str, header_key: str, *,
              timeout: float = 900, reset_cache: bool = False) -> tuple[bool, list[str], float, int, bool]:
        d = self.check_detailed(module, text, header_key, timeout=timeout, reset_cache=reset_cache)
        return d["ok"], d["errors"], d["kernel_wall_s"], d["lean_calls"], d["cache_hit"]

    def close(self):
        with self.lock:
            if self._proc is not None:
                try:
                    if self._proc.stdin:
                        self._proc.stdin.close()
                except OSError:
                    pass
                try:
                    self._proc.wait(timeout=3)
                except Exception:
                    self._kill()
                self._proc = None


class LeanWorkerPool:
    """Thread-safe pool of persistent Lean workers with import-header affinity."""

    def __init__(self, ws: Path, num_workers: int, extra_lean_path: str = "", *,
                 lean_bin: str | None = None, env: dict | None = None,
                 read_only_workspace: bool = False,
                 memory_mb: int = 0, threads: int = 0):
        """memory_mb > 0 caps each worker's heap (`lean -M`; going over is reported as the error
        "(kernel) excessive memory consumption detected"); threads > 0 sets `lean -j`."""
        if num_workers < 1:
            raise ValueError("num_workers must be >= 1")
        if lean_bin is None or env is None:
            lean_bin, env = resolve_lean_env(ws, extra_lean_path, read_only_workspace=read_only_workspace)
        lean_args: list[str] = []
        if memory_mb and memory_mb > 0:
            lean_args += ["-M", str(int(memory_mb))]
        if threads and threads > 0:
            lean_args += ["-j", str(int(threads))]
        self.lean_args = tuple(lean_args)
        self.slots = [_WorkerSlot(lean_bin, ws, env, self.lean_args) for _ in range(num_workers)]
        self._rr = 0
        self._rr_lock = threading.Lock()

    def memory_stats(self) -> dict:
        """Totals since the pool started: restarts near the memory cap, files retried after a cap hit."""
        return {"worker_recycles": sum(sl.recycled for sl in self.slots),
                "memory_retries": sum(sl.memory_retries for sl in self.slots)}

    def _pick_slot(self, header_key: str) -> _WorkerSlot:
        preferred = zlib.crc32(header_key.encode("utf-8")) % len(self.slots)
        if not self.slots[preferred].lock.locked():
            return self.slots[preferred]
        for slot in self.slots:
            if slot.last_header == header_key and not slot.lock.locked():
                return slot
        for slot in self.slots:
            if not slot.lock.locked():
                return slot
        return self.slots[preferred]

    def check_detailed(self, module: str, text: str, *, timeout: float = 900,
                       reset_cache: bool = False, olean: str | None = None) -> dict:
        """Check `text`; with `olean`, a clean file's .olean is written there by the worker
        (result then has `olean_written`, and `olean_error` if writing failed)."""
        header_key = import_header_key(text)
        slot = self._pick_slot(header_key)
        return slot.check_detailed(module, text, header_key, timeout=timeout, reset_cache=reset_cache,
                                   olean=olean)

    def check(self, module: str, text: str, *, timeout: float = 900,
              reset_cache: bool = False) -> tuple[bool, list[str], float, int, bool]:
        d = self.check_detailed(module, text, timeout=timeout, reset_cache=reset_cache)
        return d["ok"], d["errors"], d["kernel_wall_s"], d["lean_calls"], d["cache_hit"]

    def close(self):
        for slot in self.slots:
            slot.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
