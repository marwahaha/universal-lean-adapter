#!/usr/bin/env python3
"""Slurm-friendly timestamped progress bar and stall watchdog for tail -f logs.

Prints newline-terminated, immediately flushed lines to stderr so `tail -f slurm_out/*.out`
shows live completion %, ASCII bar, rate, ETA, currently active items, and stall heartbeats.
"""
from datetime import datetime
import sys
import threading
import time


def _fmt_duration(seconds: float) -> str:
    s = max(0, int(round(seconds)))
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}h{m:02d}m{sec:02d}s"
    if m:
        return f"{m}m{sec:02d}s"
    return f"{sec}s"


def _bar(done: int, total: int, width: int = 20) -> str:
    if total <= 0:
        return "[" + ("-" * width) + "]"
    frac = min(1.0, max(0.0, done / total))
    filled = int(round(frac * width))
    return "[" + ("#" * filled) + ("." * (width - filled)) + "]"


def log_line(stage: str, msg: str):
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] [{stage}] {msg}", file=sys.stderr, flush=True)


class ProgressTracker:
    """Thread-safe progress bar + background stall watchdog for long-running stages."""

    def __init__(self, stage: str, total: int | None = None, *,
                 interval_s: float = 15.0, heartbeat_s: float = 30.0,
                 bar_width: int = 20):
        self.stage = stage
        self.total = total
        self.interval_s = interval_s
        self.heartbeat_s = heartbeat_s
        self.bar_width = bar_width
        self.done = 0
        self._start = time.monotonic()
        self._last_print = 0.0
        self._last_advance = self._start
        self._active: dict[str, float] = {}
        self._last_extra = ""
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self, detail: str = ""):
        with self._lock:
            now = time.monotonic()
            self._start = now
            self._last_print = now
            self._last_advance = now
        total_str = str(self.total) if self.total is not None else "?"
        suffix = f" | {detail}" if detail else ""
        log_line(self.stage, f"START | total={total_str}{suffix}")
        if self.heartbeat_s > 0 and self._thread is None:
            self._stop.clear()
            self._thread = threading.Thread(target=self._watchdog, daemon=True)
            self._thread.start()
        return self

    def begin_item(self, item: str):
        with self._lock:
            self._active[item] = time.monotonic()

    def end_item(self, item: str):
        with self._lock:
            self._active.pop(item, None)

    def _format_status(self, now: float, *, prefix: str = "", item: str = "", extra: str = "") -> str:
        elapsed = now - self._start
        rate = self.done / elapsed if elapsed > 0 and self.done > 0 else 0.0
        parts = []
        if prefix:
            parts.append(prefix)
        if self.total is not None and self.total > 0:
            pct = 100.0 * min(self.done, self.total) / self.total
            parts.append(f"{self.done}/{self.total} ({pct:5.1f}%) {_bar(self.done, self.total, self.bar_width)}")
            rem = max(0, self.total - self.done)
            eta = _fmt_duration(rem / rate) if rate > 0 else "?"
            parts.append(f"eta={eta}")
        else:
            parts.append(f"{self.done} done")
        parts.append(f"rate={rate:.2f}/s")
        parts.append(f"elapsed={_fmt_duration(elapsed)}")
        if item:
            parts.append(f"last={item}")
        if self._active:
            now_items = sorted(self._active.items(), key=lambda kv: kv[1])
            shown = [f"{name}({_fmt_duration(now - t0)})" for name, t0 in now_items[:3]]
            if len(now_items) > 3:
                shown.append(f"+{len(now_items) - 3} more")
            parts.append("active=[" + ", ".join(shown) + "]")
        info = extra or self._last_extra
        if info:
            parts.append(info)
        return " | ".join(parts)

    def step(self, n: int = 1, *, item: str = "", extra: str = "", force: bool = False):
        line = None
        with self._lock:
            self.done += n
            now = time.monotonic()
            if n > 0:
                self._last_advance = now
            if extra:
                self._last_extra = extra
            is_first = self.done == n and n > 0
            is_done = self.total is not None and self.done >= self.total
            if force or is_first or is_done or (now - self._last_print) >= self.interval_s:
                self._last_print = now
                line = self._format_status(now, item=item, extra=extra)
        if line:
            log_line(self.stage, line)

    def _watchdog(self):
        poll = min(5.0, max(0.01, self.heartbeat_s / 3.0))
        while not self._stop.wait(poll):
            line = None
            with self._lock:
                now = time.monotonic()
                idle = now - self._last_advance
                since_print = now - self._last_print
                if idle >= self.heartbeat_s and since_print >= self.heartbeat_s:
                    self._last_print = now
                    line = self._format_status(
                        now,
                        prefix=f"HEARTBEAT (no completion for {_fmt_duration(idle)})",
                    )
            if line:
                log_line(self.stage, line)

    def finish(self, extra: str = ""):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        with self._lock:
            now = time.monotonic()
            line = self._format_status(now, prefix="DONE", extra=extra)
        log_line(self.stage, line)

    def __enter__(self):
        return self.start()

    def __exit__(self, *args):
        self.finish()
