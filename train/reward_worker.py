import argparse
import json
import os
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from _external import require  # reward / prepare_round7 come from $LEAN_MIGRATE_ROOT/train
require("reward")
from reward import LocalVerifier, publish


def sandbox_command(args):
    bwrap = shutil.which(args.bwrap)
    if not bwrap:
        raise SystemExit(f"Bubblewrap is required on the reward node: {args.bwrap}")
    prefix = [
        bwrap, "--unshare-all", "--unshare-user", "--disable-userns", "--die-with-parent", "--cap-drop", "ALL",
        "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib", "--symlink", "usr/bin", "/bin",
        "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
        "--clearenv", "--setenv", "PATH", "/usr/bin", "--setenv", "HOME", "/tmp",
        "--setenv", "ELAN_HOME", str(args.elan),
    ]
    subprocess.run(prefix + ["/usr/bin/true"], check=True)
    for path in [args.env, args.elan, args.code / "scripts", args.rules, *args.read_only]:
        path = str(path.resolve(strict=True))
        prefix += ["--ro-bind", path, path]

    # Mount just the inputs, not the worker's temporary directory or queue.
    prefix += ["--ro-bind", "{before}", "/tmp/Before.lean", "--ro-bind", "{after}", "/tmp/After.lean"]
    return tuple(prefix + [
        "--chdir", str(args.code), "/usr/bin/python3", str(args.code / "scripts" / "reward.py"),
        "--env", str(args.env), "--rules", str(args.rules), "--timeout", str(args.compile_timeout),
        "/tmp/Before.lean", "/tmp/After.lean",
    ])


def serve(queue, verifier, workers):
    queue.mkdir(mode=0o700, parents=True, exist_ok=True)
    if queue.stat().st_mode & 0o077 or queue.stat().st_uid != os.getuid():
        raise SystemExit(f"Reward queue must be owned by this account and private (chmod 700): {queue}")
    (queue / "READY").touch(exist_ok=False)
    print(f"Grace reward worker ready: {queue}", flush=True)

    def handle(job):
        try:
            try:
                payload = job.read_bytes()
            except FileNotFoundError:
                return
            row = json.loads(payload)
            args = (row["before"], row["after"], row["file"])
            result = {"details": verifier.details(*args)} if row.get("details") else {"reward": verifier(*args)}
        except (KeyError, OSError, ValueError, RuntimeError) as exc:
            result = {"error": str(exc)}
        publish(job.with_suffix(".result"), result)

    pending = {}
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            while not (queue / "STOP").exists():
                for job, future in list(pending.items()):
                    if future.done():
                        future.result()
                        del pending[job]
                for job in queue.glob("*.request"):
                    if len(pending) >= workers:
                        break
                    if job not in pending and not job.with_suffix(".result").exists():
                        pending[job] = pool.submit(handle, job)
                time.sleep(0.1)
    finally:
        (queue / "READY").unlink(missing_ok=True)


def main():
    cli = argparse.ArgumentParser(description="ARM Lean verifier for GPU GRPO jobs.")
    for required in ("queue", "code", "env", "elan", "rules"):
        cli.add_argument(f"--{required}", required=True, type=lambda path: Path(path).resolve())
    cli.add_argument("--read-only", action="append", type=Path, default=[])
    cli.add_argument("--bwrap", default="bwrap")
    cli.add_argument("--workers", type=int, default=4)
    cli.add_argument("--compile-timeout", type=float, default=30)
    args = cli.parse_args()
    if not 1 <= args.workers <= 4 or args.compile_timeout <= 0:
        cli.error("use 1–4 workers without a preload shim, and a positive compile timeout")
    verifier = LocalVerifier(sandbox_command(args), args.code, 2 * args.compile_timeout + 10)
    serve(args.queue, verifier, args.workers)


if __name__ == "__main__":
    main()
