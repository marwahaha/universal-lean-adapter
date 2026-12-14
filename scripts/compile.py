#!/usr/bin/env python3
"""Compile Lean files against one version's workspace and record the outcome as JSON lines.

  scripts/compile.py --env ENV_DIR [-j N] [--timeout S] FILE... > results.jsonl
  scripts/compile.py --env ENV_DIR --list files.txt

Each line: {"file", "ok", "errors": [{"line","col","msg"}], "n_warnings",
"deprecations": [...], "seconds", "max_rss_kb", "timeout"}.
`ok` means lean exited 0 with no error messages (warnings allowed); `sorry` is
reported as a warning by Lean, so callers decide whether it counts. `max_rss_kb` is the peak RSS of
this file's process tree (from wait4), or null if unavailable.
"""
import argparse, concurrent.futures as cf, json, os, signal, subprocess, sys, time

class _RusagePopen(subprocess.Popen):
    """Popen that reaps its child with os.wait4, keeping that child's own resource usage."""
    rusage = None

    def _try_wait(self, wait_flags):
        try:
            pid, sts, ru = os.wait4(self.pid, wait_flags)
        except ChildProcessError:
            return self.pid, 0
        if pid == self.pid:
            self.rusage = ru
        return pid, sts

def run_group(cmd, timeout, **kw):
    """Run cmd in its own session; on timeout kill the whole process group (e.g. `lake env` *and*
    the lean it started, which a plain subprocess.run timeout would orphan).
    Returns (returncode, stdout, stderr, timed_out, max_rss_kb)."""
    p = _RusagePopen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True, **kw)
    def killpg():
        try: os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError): pass
    try:
        out, err = p.communicate(timeout=timeout); to = False
    except subprocess.TimeoutExpired:
        killpg(); out, err = p.communicate(); to = True
    except BaseException:
        killpg(); p.wait(); raise
    rss = p.rusage.ru_maxrss if p.rusage else None
    if rss is not None and sys.platform == "darwin":
        rss //= 1024   # bytes on macOS, KiB on Linux
    return (-1 if to else p.returncode), out or "", err or "", to, rss

def lean_cmd(env):
    lake = os.path.join(os.environ.get("ELAN_HOME", os.path.expanduser("~/.elan")), "bin", "lake")
    return [lake, "env", "lean", "--json"]

def compile_one(env, path, timeout):
    t0 = time.time()
    code, out, err, to, rss = run_group(lean_cmd(env) + [os.path.abspath(path)], timeout, cwd=env)
    errors, warns, deps = [], 0, []
    for line in out.splitlines():
        try:
            m = json.loads(line)
        except json.JSONDecodeError:
            if line.strip():
                errors.append({"line": 0, "col": 0, "msg": line.strip()})
            continue
        sev, msg = m.get("severity"), m.get("data", "")
        pos = m.get("pos") or {}
        if sev == "error":
            errors.append({"line": pos.get("line", 0), "col": pos.get("column", 0), "msg": msg})
        elif sev == "warning":
            warns += 1
            if "deprecated" in msg:
                deps.append({"line": pos.get("line", 0), "col": pos.get("column", 0), "msg": msg})
    if code not in (0, -1) and not errors:
        errors.append({"line": 0, "col": 0, "msg": f"lean exited {code}: " + (err.strip()[-2000:] or "no output")})
    return {"file": path, "ok": code == 0 and not errors and not to, "errors": errors,
            "n_warnings": warns, "deprecations": deps, "seconds": round(time.time() - t0, 2),
            "max_rss_kb": rss, "timeout": to}

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", required=True, help="workspace dir, e.g. env/v4.34.0")
    ap.add_argument("-j", type=int, default=max(1, (os.cpu_count() or 2) // 2))
    ap.add_argument("--timeout", type=float, default=600)
    ap.add_argument("--list", help="file with one path per line")
    ap.add_argument("files", nargs="*")
    a = ap.parse_args()
    files = list(a.files)
    if a.list:
        files += [l.strip() for l in open(a.list) if l.strip()]
    env = os.path.abspath(a.env)
    with cf.ThreadPoolExecutor(a.j) as ex:
        for r in ex.map(lambda f: compile_one(env, f, a.timeout), files):
            print(json.dumps(r), flush=True)

if __name__ == "__main__":
    main()
