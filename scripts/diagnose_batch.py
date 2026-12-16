#!/usr/bin/env python3
"""Summarize what went wrong in rule-gen batches, from their saved logs (read-only).

    python3 scripts/diagnose_batch.py out/rule_gen_smoke            # all batches
    python3 scripts/diagnose_batch.py out/rule_gen_smoke b_002      # some batches

Prints, per batch:
  * files whose original failed under the source version, with their first compiler errors
    (grouped by error so a common cause stands out);
  * every LLM exchange: kind, attempt, latency, tokens, reply length, and the reply's start/end
    (enough to tell a cut-off reply from a reply without the expected code / JSON), with the reply's
    finish_reason ("length" = cut off at max_tokens) and the fixer outcome: accepted, compile_failed,
    truncated, empty_reply, bad_edits (a `search` text not found exactly once), no_edits, unparseable,
    rejected_forbidden, rejected_header.
"""
import collections
import gzip
import json
import re
import sys
from pathlib import Path


def _short(s, n):
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 3] + "..."


def _err_key(e: str) -> str:
    """Error text without position and identifiers in «» / `` so similar errors group together."""
    e = re.sub(r"^\d+:\d+:\s*", "", str(e))
    e = re.sub(r"`[^`]*`|«[^»]*»|'[^']*'", "_", e)
    return _short(e, 110)


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    out = Path(sys.argv[1])
    wanted = set(sys.argv[2:])
    bdirs = sorted(d for d in (out / "batches").iterdir() if d.is_dir() and (not wanted or d.name in wanted))
    for bd in bdirs:
        print(f"\n===== {bd.name} =====")
        summ = bd / "batch_summary.json"
        if summ.is_file():
            s = json.loads(summ.read_text())
            print("counts:", {k: s.get(k) for k in ("total", "old_ok", "old_failed", "unchanged_ok", "broken_new",
                                                   "fixed_by_llm", "deferred", "failed", "timeouts",
                                                   "memory_limits", "worker_failures", "llm_calls",
                                                   "completion_tokens")})
            st3 = s.get("step3") or {}
            if st3:
                print("step3:", {k: st3.get(k) for k in ("pending_files", "attempts", "ruleset_updated", "error")})
        logs = bd / "step2_logs.jsonl"
        if logs.is_file():
            recs = [json.loads(l) for l in logs.open() if l.strip()]
            src_err = [r for r in recs if r.get("status") == "source_error"]
            print(f"\n-- {len(src_err)} original file(s) failing under the source version --")
            groups = collections.Counter()
            for r in src_err:
                errs = r.get("old_errors") or ["(no error text recorded)"]
                groups[_err_key(errs[0])] += 1
            for k, n in groups.most_common(10):
                print(f"  {n:3d} x {k}")
            for r in src_err[:6]:
                print(f"  {r['module']}  (wall {r.get('wall_s')}s)")
                for e in (r.get("old_errors") or [])[:3]:
                    print(f"      {_short(e, 300)}")
            other = collections.Counter(r.get("status") for r in recs)
            print("statuses:", dict(other))
        llm = bd / "llm_logs.jsonl.gz"
        if llm.is_file():
            with gzip.open(llm, "rt", encoding="utf-8") as fh:
                lrecs = [json.loads(l) for l in fh if l.strip()]
            print(f"\n-- {len(lrecs)} LLM exchange(s) --")
            outcomes = collections.Counter(r.get("outcome") for r in lrecs if r.get("kind") == "fixer")
            if outcomes:
                print("fixer outcomes:", dict(outcomes))
            for r in lrecs:
                resp = r.get("response")
                head = f"  [{r.get('kind')}] {r.get('module', '')} attempt {r.get('attempt', '')}"
                if r.get("error"):
                    print(f"{head}: ERROR {_short(r['error'], 200)}")
                    continue
                if resp is None:
                    print(f"{head}: no response recorded")
                    continue
                print(f"{head}: {r.get('latency_s')}s, completion_tokens={r.get('completion_tokens')}, "
                      f"finish={r.get('finish_reason')}, reply {len(resp)} chars, outcome={r.get('outcome', '')}")
                if r.get("problem"):
                    print(f"      problem: {_short(r['problem'], 300)}")
                print(f"      starts: {_short(resp[:200], 200)!r}")
                print(f"      ends:   {_short(resp[-200:], 200)!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
