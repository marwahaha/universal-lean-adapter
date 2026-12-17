#!/usr/bin/env python3
"""Publish rule-gen artifacts to a Hugging Face dataset repo: one commit per finished batch.

Each batch commit contains
  releases/<b_tag>_r_<j>/tarballs/level_<d>_*.tar.gz   migrated sources + compiled .oleans of that level (<50MB parts)
  releases/<b_tag>_r_<j>/manifest.json
  rulesets/r_<j>/...                                   the ruleset applied in the batch (first time it is used)
  batches/<b_tag>/batch_summary.json, step2_logs.jsonl, llm_logs.jsonl.gz, promotion_report.json
  graph_status.jsonl.gz                                every file processed so far: graph row + what the upgrade did
  README.md                                            regenerated: last applied ruleset, its hit rate, per-batch table

Used automatically by rule_gen_loop.py --hf-repo (in a background thread, so uploads never block or
abort the run), or by hand, e.g. to push batches that failed to upload:

  python3 scripts/hf_push.py --repo USER/NAME --run-dir out/rule_gen_v434            # all not-yet-pushed batches
  python3 scripts/hf_push.py --repo USER/NAME --run-dir out/rule_gen_v434 --batches b_003 --dry-run

Authentication: `hf auth login` once (token cached in ~/.cache/huggingface) or HF_TOKEN in the
environment. The token is never read from or written to this repository. Push state (pushed and
pending batches) is kept in RUN_DIR/hf_state.json, so a run that resumes also retries pending pushes.
"""
import argparse
import hashlib
import gzip
import json
import queue
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import corpus_source
from progress import log_line

STATE_FILE = "hf_state.json"


def _is_secret(path: Path) -> bool:
    name = path.name.lower()
    return name == "secrets.json" or name.startswith(".env") or name.endswith(".env") or "token" in name


def _batch_tags(run_dir: Path) -> list[str]:
    return sorted(p.parent.name for p in (run_dir / "batches").glob("b_*/batch_summary.json"))


def _load_summaries(run_dir: Path) -> list[dict]:
    out = []
    for tag in _batch_tags(run_dir):
        try:
            out.append(json.loads((run_dir / "batches" / tag / "batch_summary.json").read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return out


def _pct(num: int, den: int) -> str:
    return f"{100 * num / den:.1f}% ({num:,}/{den:,})" if den else "n/a (no broken files)"


def _final_counts(run_dir: Path) -> dict | None:
    """Latest state of every processed file (graph_status.jsonl.gz), or None without that file."""
    p = run_dir / "graph_status.jsonl.gz"
    if not p.is_file():
        return None
    c = {k: 0 for k in ("files", "ok", "unchanged_ok", "fixed_by_rules", "fixed_by_llm", "fixed_by_human", "needs_fix",
                        "blocked", "source", "other")}
    with gzip.open(p, "rt", encoding="utf-8") as fh:
        for line in fh:
            r = json.loads(line)
            c["files"] += 1
            st, ns = r.get("status") or "", r.get("new_status")
            if ns == "ok":
                c["ok"] += 1
                if st in ("unchanged_ok", "fixed_by_rules", "fixed_by_llm", "fixed_by_human"):
                    c[st] += 1
            elif ns == "needs_fix":
                c["needs_fix"] += 1
            elif ns == "blocked":
                c["blocked"] += 1
            elif st.startswith("source_"):
                c["source"] += 1
            else:
                c["other"] += 1
    return c


def _lab_line(run_dir: Path) -> list[str]:
    """Status line for the rule lab (streaming runs), from OUT/lab/buckets.jsonl."""
    p = run_dir / "lab" / "buckets.jsonl"
    if not p.is_file():
        return []
    rows = [json.loads(l) for l in p.read_text(encoding="utf-8").splitlines() if l.strip()]
    if not rows:
        return []
    return [f"- Rule lab: {len(rows)} bucket(s) of broken files, {sum(r.get('files', 0) for r in rows):,} files; "
            f"{sum(r.get('kept', 0) for r in rows)} rule set(s) kept (latest `{rows[-1].get('ruleset', '')}`), "
            f"fixing {sum(r.get('compiled_after', 0) - r.get('compiled_before', 0) for r in rows):,} of those files "
            f"in the lab; ${sum(float(r.get('cost_usd') or 0) for r in rows):,.2f}"]


def render_readme(run_dir: Path, repo_id: str, from_v: str, to_v: str) -> str:
    """Dataset card built from the local batch summaries (so it is always complete and in order)."""
    sums = _load_summaries(run_dir)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        "---",
        "license: apache-2.0",
        f"pretty_name: Formalpedia Lean upgrade {from_v} to {to_v}",
        "tags: [lean4, mathlib, formal-mathematics, code-migration]",
        "---",
        "",
        f"# Formalpedia Lean upgrade: {from_v} → {to_v}",
        "",
        "Batch-by-batch output of the rule-gen pipeline (`universal-lean-adapter`): Formalpedia files "
        f"migrated from Lean {from_v} to {to_v}. A file that compiles unchanged is published as is; one that "
        "breaks is rewritten by deterministic rules (renames mined from Mathlib, plus rules written by an LLM "
        "and kept only if they verifiably fix files without changing any statement) and, in some runs, "
        "repaired per file by an LLM. Every published file compiles under "
        f"{to_v}. Source corpus: "
        "[Formalpedia](https://github.com/prove2me/formalpedia) (Apache-2.0); each file keeps its original "
        "provenance header.",
        "",
        f"_Last updated {now}._",
        "",
    ]
    commits = list(dict.fromkeys(b["formalpedia_commit"] for b in sums if b.get("formalpedia_commit")))
    if commits:
        lines += ["**Formalpedia snapshot:** " + ", ".join(
            f"[`{c[:12]}`]({corpus_source.tree_url({'commit': c})})" for c in commits), ""]
    if not sums:
        lines += ["No batches published yet.", ""]
        return "\n".join(lines) + "\n"

    last = sums[-1]
    last_rs = last.get("ruleset_used", "r_000")
    same_rs = [b for b in sums if b.get("ruleset_used") == last_rs]
    tot = lambda key, bs=sums: sum(int(b.get(key) or 0) for b in bs)  # noqa: E731
    final = _final_counts(run_dir)
    if final:
        # From graph_status.jsonl.gz: each file once, in its latest state (a re-check may have fixed it).
        files_line = (f"- Files processed: {final['files']:,}. Migrated OK: {final['ok']:,} (unchanged "
                      f"{final['unchanged_ok']:,}, by rules {final['fixed_by_rules']:,}, by LLM {final['fixed_by_llm']:,}, "
                      f"by hand {final['fixed_by_human']:,}); "
                      f"needs fix {final['needs_fix']:,}; blocked {final['blocked']:,}; "
                      f"original fails under {from_v} {final['source']:,}; other failures {final['other']:,}")
    else:
        ok = tot("unchanged_ok") + tot("fixed_by_rules") + tot("fixed_by_llm")
        files_line = (f"- Files migrated OK: {ok:,} (unchanged {tot('unchanged_ok'):,}, by rules {tot('fixed_by_rules'):,}, "
                      f"by LLM {tot('fixed_by_llm'):,}); failed {tot('failed'):,}; blocked {tot('blocked'):,}")
    lines += [
        "## Status",
        "",
        f"- **Last applied ruleset: `{last_rs}`** (batch `{last['batch']}`, level {last.get('level', '?')})",
        f"  - hit rate in `{last['batch']}`: **{_pct(int(last.get('fixed_by_rules') or 0), int(last.get('broken_new') or 0))}**",
        f"  - hit rate over all {len(same_rs)} batch(es) it was applied to: "
        f"{_pct(tot('fixed_by_rules', same_rs), tot('broken_new', same_rs))}",
        f"- Batches published: {len(sums)} (levels {min(b.get('level', 0) or 0 for b in sums)}–"
        f"{max(b.get('level', 0) or 0 for b in sums)})",
        files_line,
        f"- LLM usage in the batches: {tot('llm_calls'):,} calls, {tot('total_tokens'):,} tokens, "
        f"${sum(float(b.get('cost_usd') or 0) for b in sums):,.2f}",
        *_lab_line(run_dir),
        "",
        "**Hit rate** = files fixed by the ruleset alone ÷ files that compile under "
        f"{from_v} but break unchanged under {to_v} (\"broken\"). Files that need no change, or that are "
        "blocked by a failed dependency, are not counted.",
        "",
        "## Batches",
        "",
        "Files are processed in dependency order: a batch holds files of one level, and a file of level d "
        "imports only Mathlib and files of lower levels. Its migrated sources and `.olean`s are published "
        "with the batch.",
        "",
        "| Batch | Level | Files | Unchanged | Ruleset | Broken | By rules | Hit rate | By LLM | By hand | Needs fix | Failed | Blocked | New ruleset | Cost |",
        "|---|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|",
    ]
    for b in sums:
        hr = b.get("hit_rate")
        step3 = b.get("step3") or {}
        kind = " (re-check)" if b.get("recheck") else (" (level retry)" if b.get("level_retry") else "")
        lines.append(
            f"| `{b['batch']}`{kind} | {b.get('level', '')} | {int(b.get('total') or 0):,} | "
            f"{int(b.get('unchanged_ok') or 0):,} | `{b.get('ruleset_used', '')}` | {int(b.get('broken_new') or 0):,} | "
            f"{int(b.get('fixed_by_rules') or 0):,} | {'' if hr is None else f'{100 * hr:.1f}%'} | "
            f"{int(b.get('fixed_by_llm') or 0):,} | {int(b.get('fixed_by_human') or 0):,} | "
            f"{int(b.get('needs_fix') or 0):,} | {int(b.get('failed') or 0):,} | "
            f"{int(b.get('blocked') or 0):,} | "
            f"{'`' + step3['ruleset_id'] + '`' if step3.get('ruleset_updated') else ''} | "
            f"${float(b.get('cost_usd') or 0):,.2f} |")
    lines += [
        "",
        "### Columns",
        "",
        "| Column | Meaning |",
        "|---|---|",
        "| Batch | Batch id. **(re-check)**: not new files but earlier *needs fix* and *blocked* files, run again "
        "because the ruleset improved. **(level retry)**: files that failed earlier in the level, run again "
        "with a newer ruleset. |",
        "| Level | Dependency level of the batch's files (0 = imports only Mathlib). |",
        "| Files | Files processed in the batch. |",
        f"| Unchanged | Compiled under {to_v} as they are; published without any change. |",
        "| Ruleset | The rewrite ruleset applied to files that broke (`rulesets/<id>/`). |",
        f"| Broken | Compile under {from_v} but fail unchanged under {to_v}: what the upgrade has to fix. "
        f"Files whose original already fails under {from_v} are not counted (nothing to upgrade). |",
        "| By rules | Broken files that compile after the ruleset was applied; published rewritten. |",
        "| Hit rate | By rules ÷ Broken: how much of the breakage the ruleset fixed on its own. |",
        "| By LLM | Broken files repaired per file by an LLM (0 in runs without per-file repair). |",
        "| By hand | Broken files fixed by a person (see *Fixing files by hand*), checked like rule fixes. |",
        "| Needs fix | Broken files the ruleset did not fix. They feed the rule lab, which writes new rules, "
        "and are tried again in a later re-check batch. |",
        "| Failed | Gave up on the file: per-file repair failed, or the check timed out / hit the memory cap. |",
        "| Blocked | Not checked: a file it imports is not migrated (yet). Re-checked once it is. |",
        "| New ruleset | Ruleset promoted at the end of the batch by the in-loop rule synthesis (runs with "
        "per-file repair); in streaming runs new rulesets come from the rule lab and show in *Ruleset*. |",
        "| Cost | LLM spend of the batch (per-file repair and in-loop rule synthesis; the rule lab's spend is "
        "not included). |",
        "",
        "A file can appear in several batches (e.g. *needs fix*, then *by rules* in a re-check). The status "
        "totals above count each file once, in its latest state; `graph_status.jsonl.gz` lists them.",
        "",
        "## Fixing files by hand",
        "",
        "`failures/` holds every file that is not migrated, with Lean's errors and its original source, the "
        "ones that block the most other files first. To contribute a fix, open a pull request on this dataset "
        "that adds the fixed file as `contributions/<path>`; the rules (compile under the new version, keep "
        "every statement, no `sorry`) are in `failures/README.md`. Accepted fixes are published as *by hand* "
        "in a later batch.",
    ]
    lines += [
        "",
        "## Layout",
        "",
        "- `releases/<batch>_r_<j>/tarballs/level_<d>_src_part_*.tar.gz`: migrated `.lean` sources of the batch "
        "(one level), each part < 50 MB",
        "- `releases/<batch>_r_<j>/tarballs/level_<d>_olean*.tar.gz`: their compiled `.olean` files",
        "- `releases/<batch>_r_<j>/manifest.json`: tarball contents and checksums",
        "- `rulesets/r_<j>/`: each ruleset, uploaded with the first batch that applied it",
        "- `failures/`: every file not migrated (yet): `index.jsonl` (errors, how many files each one blocks), "
        "original sources in `src/`, the rules' partial output in `after_rules/`; see `failures/README.md`",
        "- `graph_status.jsonl.gz`: every file processed so far with its imports and latest state "
        "(`status`, `new_status`, `changed`, `fixed_by`, `batch`, `ruleset`)",
        "- `batches/<batch>/batch_summary.json`: counts, hit rate, Lean and LLM telemetry",
        "- `batches/<batch>/step2_logs.jsonl`: one record per file (status, errors, timings)",
        "- `batches/<batch>/llm_logs.jsonl.gz`: every fixer and rule-gen request and response",
        "- `batches/<batch>/promotion_report.json`: A/B gate results when new rules were proposed",
        "",
    ]
    return "\n".join(lines) + "\n"


def batch_files(run_dir: Path, b_tag: str, *, include_ruleset: bool = True) -> list[tuple[str, Path]]:
    """(path_in_repo, local_path) for everything a batch commit uploads (README excluded)."""
    b_dir = run_dir / "batches" / b_tag
    summary = json.loads((b_dir / "batch_summary.json").read_text(encoding="utf-8"))
    files: list[tuple[str, Path]] = []
    for name in ("batch_summary.json", "step2_logs.jsonl", "llm_logs.jsonl.gz", "promotion_report.json"):
        if (b_dir / name).is_file():
            files.append((f"batches/{b_tag}/{name}", b_dir / name))
    rel_dir = Path(summary["release_dir"]) if summary.get("release_dir") else None
    if rel_dir is not None and not rel_dir.is_dir():
        rel_dir = run_dir / "releases" / rel_dir.name   # run dir moved since the batch ran
    if rel_dir is not None and rel_dir.is_dir():
        if (rel_dir / "manifest.json").is_file():
            files.append((f"releases/{rel_dir.name}/manifest.json", rel_dir / "manifest.json"))
        for tb in sorted((rel_dir / "tarballs").glob("*.tar.gz")):
            if tb.name.startswith("ruleset_and_logs"):   # ruleset + logs are uploaded as plain files instead
                continue
            files.append((f"releases/{rel_dir.name}/tarballs/{tb.name}", tb))
    if (run_dir / "graph_status.jsonl.gz").is_file():     # cumulative: the latest copy is always the right one
        files.append(("graph_status.jsonl.gz", run_dir / "graph_status.jsonl.gz"))
    rs = summary.get("ruleset_used")
    rs_dir = run_dir / "rulesets" / rs if rs else None
    if include_ruleset and rs_dir is not None and rs_dir.is_dir():
        for p in sorted(rs_dir.rglob("*")):
            if p.is_file() and "__pycache__" not in p.parts:
                files.append((f"rulesets/{rs}/{p.relative_to(rs_dir).as_posix()}", p))
    bad = [str(p) for _, p in files if _is_secret(p)]
    if bad:
        raise ValueError(f"refusing to upload secret-looking files: {bad}")
    return files


def failures_changes(run_dir: Path, pushed: dict[str, str]) -> tuple[list[tuple[str, Path]], list[str], dict]:
    """OUT/failures/ against what was pushed before ({path_in_repo: sha1}): (files to upload, paths to
    delete, new state). Only changed files are uploaded; files that left the folder are deleted."""
    root = run_dir / "failures"
    now = {}
    if root.is_dir():
        for p in sorted(root.rglob("*")):
            if p.is_file() and not p.name.endswith(".partial"):
                if _is_secret(p):
                    raise ValueError(f"refusing to upload secret-looking file: {p}")
                now[f"failures/{p.relative_to(root).as_posix()}"] = (hashlib.sha1(p.read_bytes()).hexdigest(), p)
    add = [(k, p) for k, (h, p) in now.items() if pushed.get(k) != h]
    gone = sorted(k for k in pushed if k not in now)
    return add, gone, {k: h for k, (h, _) in now.items()}


class HFPublisher:
    """Commits finished batches to a Hugging Face dataset repo from a background thread."""

    def __init__(self, repo_id: str, run_dir: Path, *, private: bool = False, from_v: str = "v4.33.1",
                 to_v: str = "v4.34.0", api=None, op_factory=None, del_factory=None, max_attempts: int = 4,
                 retry_delay_s: float = 30.0, sleep=time.sleep):
        self.repo_id = repo_id
        self.run_dir = Path(run_dir)
        self.private = private
        self.from_v, self.to_v = from_v, to_v
        self.api = api
        self.op_factory = op_factory
        self.del_factory = del_factory
        self.max_attempts = max_attempts
        self.retry_delay_s = retry_delay_s
        self.sleep = sleep
        self._lock = threading.Lock()
        self._queue: queue.Queue = queue.Queue()
        self._queued: set[str] = set()
        self._thread: threading.Thread | None = None
        self._stopping = False
        self.state_path = self.run_dir / STATE_FILE
        self.state = {"repo_id": repo_id, "pushed": [], "rulesets": [], "pending": [], "last_error": None}
        if self.state_path.is_file():
            old = json.loads(self.state_path.read_text(encoding="utf-8"))
            if old.get("repo_id") == repo_id:
                self.state.update(old)

    # -- setup ---------------------------------------------------------------------------------
    def connect(self):
        """Fail fast (before hours of compute) if the library, login or repo are not usable."""
        if self.api is None:
            try:
                from huggingface_hub import HfApi
            except ImportError as exc:
                raise RuntimeError("--hf-repo needs huggingface_hub: pip install -U huggingface_hub") from exc
            self.api = HfApi()
        if self.op_factory is None:
            from huggingface_hub import CommitOperationAdd

            def _op(path_in_repo, src):
                return CommitOperationAdd(path_in_repo=path_in_repo,
                                          path_or_fileobj=str(src) if isinstance(src, Path) else src)
            self.op_factory = _op
        if self.del_factory is None:
            from huggingface_hub import CommitOperationDelete
            self.del_factory = lambda path_in_repo: CommitOperationDelete(path_in_repo=path_in_repo)
        try:
            who = self.api.whoami()
        except Exception as exc:
            raise RuntimeError("not logged in to Hugging Face: run `hf auth login` or set HF_TOKEN") from exc
        self.api.create_repo(self.repo_id, repo_type="dataset", private=self.private, exist_ok=True)
        log_line("hf_push", f"publishing to https://huggingface.co/datasets/{self.repo_id} as "
                 f"{(who or {}).get('name', '?')} ({'private' if self.private else 'public'} if newly created)")

    def start(self, *, backfill: bool = False):
        """Start the upload thread. backfill: also upload finished batches that were never queued (a run
        resumed with --hf-repo added); only for resumed runs, a fresh run rebuilds b_001.. itself."""
        self.connect()
        self._thread = threading.Thread(target=self._worker, name="hf_push", daemon=True)
        self._thread.start()
        for tag in list(self.state["pending"]):   # left over from an interrupted run
            self._enqueue(tag)
        # Finished batches never queued (e.g. a run resumed with --hf-repo added): upload them too.
        earlier = [t for t in _batch_tags(self.run_dir)
                   if t not in self.state["pushed"] and t not in self.state["pending"]] if backfill else []
        if earlier:
            log_line("hf_push", f"uploading {len(earlier)} earlier batch(es) not on the Hub yet")
        for tag in earlier:
            self._enqueue(tag)

    # -- queueing ------------------------------------------------------------------------------
    def _save(self):
        tmp = self.state_path.with_suffix(".json.partial")
        tmp.write_text(json.dumps(self.state, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self.state_path)

    def _enqueue(self, b_tag: str):
        with self._lock:
            if b_tag in self._queued:
                return
            self._queued.add(b_tag)
            if b_tag not in self.state["pending"]:
                self.state["pending"].append(b_tag)
                self._save()
        self._queue.put(b_tag)

    def submit(self, b_tag: str):
        """Queue a finished batch; earlier failed pushes are retried first."""
        with self._lock:
            retry = [t for t in self.state["pending"] if t not in self._queued]
        for t in retry:
            self._enqueue(t)
        self._enqueue(b_tag)

    def finish(self, timeout: float | None = None) -> dict:
        """Wait for queued commits (normal end of a run); give failed ones one more try."""
        with self._lock:
            retry = [t for t in self.state["pending"] if t not in self._queued]
        for t in retry:
            self._enqueue(t)
        self._queue.put(None)
        if self._thread is not None:
            self._thread.join(timeout)
        return self.status()

    def stop(self):
        """Stop after the current commit without waiting (crash path); pending batches stay recorded."""
        self._stopping = True
        self._queue.put(None)

    def status(self) -> dict:
        with self._lock:
            return {"repo_id": self.repo_id, "pushed": len(self.state["pushed"]),
                    "pending": list(self.state["pending"]), "last_error": self.state["last_error"]}

    # -- pushing -------------------------------------------------------------------------------
    def _worker(self):
        while True:
            tag = self._queue.get()
            if tag is None or self._stopping:
                return
            try:
                self.push_batch(tag)
            except Exception as exc:   # logged and left pending; retried with the next batch or --resume
                with self._lock:
                    self.state["last_error"] = f"{tag}: {type(exc).__name__}: {exc}"[:1000]
                    self._save()
                log_line("hf_push", f"giving up on {tag} for now ({type(exc).__name__}: {exc}); will retry later"[:400])
            finally:
                with self._lock:
                    self._queued.discard(tag)

    def push_batch(self, b_tag: str):
        with self._lock:
            ruleset_known = set(self.state["rulesets"])
        summary = json.loads((self.run_dir / "batches" / b_tag / "batch_summary.json").read_text(encoding="utf-8"))
        rs = summary.get("ruleset_used")
        files = batch_files(self.run_dir, b_tag, include_ruleset=rs not in ruleset_known)
        readme = render_readme(self.run_dir, self.repo_id, self.from_v, self.to_v).encode("utf-8")
        hr = summary.get("hit_rate")
        title = (f"{b_tag}: level {summary.get('level')}, {summary.get('total', 0)} files, {rs}"
                 f"{'' if hr is None else f', hit rate {100 * hr:.1f}%'}")
        step3 = summary.get("step3") or {}
        body = json.dumps({k: summary.get(k) for k in (
            "unchanged_ok", "fixed_by_rules", "fixed_by_llm", "failed", "blocked", "broken_new", "cost_usd")}
            | ({"promoted": step3.get("ruleset_id")} if step3.get("ruleset_updated") else {}))
        with self._lock:
            f_add, f_del, f_state = failures_changes(self.run_dir, dict(self.state.get("failures_files") or {}))
        ops = ([self.op_factory(p, src) for p, src in files + f_add] + [self.op_factory("README.md", readme)]
               + [self.del_factory(p) for p in f_del])
        for attempt in range(1, self.max_attempts + 1):
            try:
                self.api.create_commit(repo_id=self.repo_id, repo_type="dataset", operations=ops,
                                       commit_message=title, commit_description=body)
                break
            except Exception as exc:
                if attempt == self.max_attempts or self._stopping:
                    raise
                log_line("hf_push", f"{b_tag}: commit attempt {attempt} failed ({type(exc).__name__}: {exc}); retrying"[:400])
                self.sleep(self.retry_delay_s * attempt)
        with self._lock:
            if b_tag in self.state["pending"]:
                self.state["pending"].remove(b_tag)
            if b_tag not in self.state["pushed"]:
                self.state["pushed"].append(b_tag)
            self.state["failures_files"] = f_state
            if rs and rs not in self.state["rulesets"] and any(p.startswith(f"rulesets/{rs}/") for p, _ in files):
                self.state["rulesets"].append(rs)
            self._save()
        log_line("hf_push", f"pushed {title} ({len(files) + len(f_add) + 1} files"
                 + (f", {len(f_del)} deleted)" if f_del else ")"))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", required=True, help="Hugging Face dataset repo id, e.g. user/lean-upgrade-v4.34")
    ap.add_argument("--run-dir", type=Path, required=True, help="rule_gen_loop.py --out directory")
    ap.add_argument("--batches", nargs="*", help="Batch tags to push (default: every batch not yet pushed)")
    ap.add_argument("--private", action="store_true", help="Create the repo private if it does not exist (default: public)")
    ap.add_argument("--from", dest="from_v", default="v4.33.1")
    ap.add_argument("--to", dest="to_v", default="v4.34.0")
    ap.add_argument("--dry-run", action="store_true", help="List what each commit would upload; upload nothing")
    args = ap.parse_args()

    run_dir = args.run_dir.resolve()
    pub = HFPublisher(args.repo, run_dir, private=args.private, from_v=args.from_v, to_v=args.to_v)
    tags = args.batches or [t for t in _batch_tags(run_dir) if t not in pub.state["pushed"]]
    if args.dry_run:
        known = set(pub.state["rulesets"])
        for t in tags:
            rs = json.loads((run_dir / "batches" / t / "batch_summary.json").read_text())["ruleset_used"]
            files = batch_files(run_dir, t, include_ruleset=rs not in known)
            known.add(rs)
            size = sum(p.stat().st_size for _, p in files)
            print(f"{t}: {len(files) + 1} files, {size / 1e6:.1f} MB")
            for path_in_repo, p in files:
                print(f"  {path_in_repo}  ({p.stat().st_size:,} B)")
            print("  README.md")
        return
    pub.connect()
    for t in tags:
        pub.push_batch(t)
    print(json.dumps(pub.status(), indent=2))


if __name__ == "__main__":
    main()
