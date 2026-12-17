#!/usr/bin/env python3
"""Rule lab: turn buckets of files that break under the target version into verified rules.

Works next to `rule_gen_loop.py --no-llm` (the streamer), which publishes every file that compiles
unchanged or after the current rules, and appends each file still broken to OUT/broken.jsonl (the
bucket). The lab:

  1. waits until the bucket holds --bucket-size files it has not taken yet, then takes them;
  2. groups them by error (`unknown identifier \\`Foo.bar\\``, a missing module, the same message with
     names blanked out, ...), largest group first;
  3. for a group, asks the rule-gen LLM for general rules (renames, module renames, regex rules),
     showing a few examples with the code around each error and, for a missing name, the names that
     really exist in the target Mathlib;
  4. applies the candidate ruleset to every file of the bucket and compiles ONLY the files whose
     text it changes (a rule that does not touch a file cannot break it). It keeps the rules if no
     file that compiled breaks, and files got fixed or lost more errors than they gained; otherwise
     it tells the LLM what happened and asks again (--attempts per group);
  5. publishes each improvement to LAB/current (with a VERSION file): the streamer, run with
     --watch-ruleset LAB/current, uses it from its next batch on.

Rounds over the groups repeat until a round makes no progress (or --rounds). Then the bucket is
done (files still broken stay so until a later pass) and the lab waits for the next one.

    python3 scripts/rule_lab.py --run-dir OUT --src SRC --new-ws WS --bucket-size 100 [--watch]

State (current ruleset, taken files) lives in LAB/lab_state.json, compile results in LAB/cache.jsonl,
one line per attempt in LAB/attempts.jsonl, every LLM exchange in LAB/llm_logs.jsonl.
"""
import argparse
import collections
import concurrent.futures as cf
import difflib
import gzip
import hashlib
import json
import re
import shutil
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import lean_stage  # noqa: E402
import lean_worker_pool  # noqa: E402
import llm_api  # noqa: E402
import rule_engine  # noqa: E402
import squashfs_reader  # noqa: E402
from progress import log_line  # noqa: E402
from reward import forbidden_counts, headers  # noqa: E402

REPO = HERE.parent
STATE = "lab_state.json"
SNIPPET = 6               # lines of code shown on each side of an error
MAX_EXAMPLES = 6

_POS = re.compile(r"^\s*(\d+):\d+:\s*")
# Lean 4.34 capitalizes these ("Unknown constant `X`"): match either case.
_SPECIFIC = re.compile(r"^(unknown (?:identifier|constant|namespace|tactic|attribute|module prefix|module)|"
                       r"bad import|invalid field)\b", re.I)
_MISSING_MOD = re.compile(r"object file .*? of module (\S+) does not exist")
_QUOTED = re.compile(r"`([^`]+)`|'([^']+)'|«([^»]+)»")


# ---------------------------------------------------------------- errors

def error_line(e: str) -> int | None:
    m = _POS.match(str(e))
    return int(m.group(1)) if m else None


def error_key(e: str) -> str:
    """Group key of a compiler error. Missing names / modules keep the name (a rename fixes exactly
    that name everywhere); other messages have their quoted parts blanked out."""
    first = _POS.sub("", str(e)).strip().split("\n", 1)[0]
    m = _MISSING_MOD.search(first)
    if m:
        return f"missing module {m.group(1)}"
    if _SPECIFIC.match(first):
        return first[:160]
    return _QUOTED.sub("_", first)[:120]


def missing_name(key: str) -> str | None:
    m = re.match(r"unknown (?:identifier|constant)\s+[`'«]([^`'»]+)", key, re.I)
    return m.group(1) if m else None


# ---------------------------------------------------------------- target-version names

class NameIndex:
    """Declarations of the target Mathlib (decl2mod-<to>.tsv.gz), for 'did you mean' candidates."""

    def __init__(self, path: Path | None):
        self.by_ns: dict[str, list[str]] = collections.defaultdict(list)
        self.by_last: dict[str, list[str]] = collections.defaultdict(list)
        self.module: dict[str, str] = {}
        if path and path.is_file():
            with gzip.open(path, "rt", encoding="utf-8") as fh:
                for line in fh:
                    name, _, mod = line.rstrip("\n").partition("\t")
                    ns, _, last = name.rpartition(".")
                    self.by_ns[ns].append(name)
                    self.by_last[last.lower()].append(name)
                    self.module[name] = mod

    def candidates(self, name: str, n: int = 8) -> list[str]:
        ns, _, last = name.rpartition(".")
        out = list(dict.fromkeys(self.by_last.get(last.lower(), [])[:n]))
        pool = self.by_ns.get(ns, []) if ns else []
        out += [c for c in difflib.get_close_matches(name, pool, n=n, cutoff=0.6) if c not in out]
        return out[: n + 4]


def load_removal_hints(rules_dir: Path) -> dict[str, str]:
    p = rules_dir / "removal_hints.jsonl"
    out = {}
    if p.is_file():
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                out[r["name"]] = str(r.get("message", "")).split("\n", 1)[0][:200]
    return out


# ---------------------------------------------------------------- bucket

def load_bucket(run_dir: Path) -> list[dict]:
    """Files in OUT/broken.jsonl (latest record per module) that are not ok by now (graph_status)."""
    recs: dict[str, dict] = {}
    p = run_dir / "broken.jsonl"
    if p.is_file():
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                recs[r["module"]] = r
    gs = run_dir / "graph_status.jsonl.gz"
    if gs.is_file() and recs:
        with gzip.open(gs, "rt", encoding="utf-8") as fh:
            for line in fh:
                r = json.loads(line)
                if r.get("new_status") == "ok":
                    recs.pop(r["module"], None)
    return list(recs.values())


class Sources:
    def __init__(self, src: Path, prefix: str = ""):
        self.src = Path(src).resolve()
        self.arch = (squashfs_reader.SquashFSArchive(self.src, prefix=prefix)
                     if squashfs_reader.is_squashfs_path(self.src) else None)
        if self.arch is None:
            # same lookup as the streamer: the corpus may sit in a subdirectory of the mounted image
            self.src = squashfs_reader.resolve_corpus_dir(self.src)

    def read(self, rel: str) -> str:
        return self.arch.read_text(rel) if self.arch else (self.src / rel).read_text(encoding="utf-8")


class LabFile:
    def __init__(self, rec: dict, orig: str):
        self.module, self.path = rec["module"], rec["path"]
        self.orig = orig
        self.errors_orig = [str(e) for e in rec.get("errors_original") or rec.get("errors") or []]
        self.text, self.ok, self.errors = orig, False, list(self.errors_orig)


# ---------------------------------------------------------------- compiling

class Checker:
    """Compiles (module, text) pairs with the worker pool; results cached in LAB/cache.jsonl."""

    def __init__(self, pool, cache_path: Path, timeout: float, jobs: int):
        self.pool, self.cache_path, self.timeout, self.jobs = pool, cache_path, timeout, max(1, jobs)
        self.memo: dict[str, tuple[bool, list[str]]] = {}
        self.calls = 0
        self._lock = threading.Lock()
        if cache_path.is_file():
            for line in cache_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    r = json.loads(line)
                    self.memo[r["k"]] = (r["ok"], r["errors"])

    @staticmethod
    def key(mod: str, text: str) -> str:
        return hashlib.sha1(f"{mod}\0{text}".encode()).hexdigest()

    def _one(self, mod: str, text: str) -> tuple[bool, list[str]]:
        d = self.pool.check_detailed(mod, text, timeout=self.timeout)
        res = (bool(d["ok"]), [str(e) for e in d["errors"][:30]])
        with self._lock:
            self.calls += 1
            self.memo[self.key(mod, text)] = res
            with self.cache_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps({"k": self.key(mod, text), "ok": res[0], "errors": res[1]}) + "\n")
        return res

    def check_many(self, items: list[tuple[str, str]]) -> list[tuple[bool, list[str]]]:
        todo = {self.key(m, t): (m, t) for m, t in items if self.key(m, t) not in self.memo}
        if todo:
            with cf.ThreadPoolExecutor(max_workers=self.jobs) as ex:
                list(ex.map(lambda mt: self._one(*mt), todo.values()))
        return [self.memo[self.key(m, t)] for m, t in items]


def apply_rules_to(f: LabFile, ruleset: Path) -> str:
    return rule_engine.apply_ruleset(f.orig, ruleset, f.errors_orig)[0]


def unsafe_changes(before: str, after: str, *, allow_statement_changes: bool, errors=None) -> list[str]:
    """Why `after` is not an acceptable rewrite of `before`: a declaration removed or renamed, a
    forbidden construct added, or (unless allowed: renames of Mathlib names appear in statements) a
    statement changed. Compiling is not enough: deleting a failing theorem also 'fixes' a file."""
    out = []
    fb, fa = forbidden_counts(before), forbidden_counts(after)
    added = [w for w in fb if fa[w] > fb[w]]
    if added:
        out.append("adds " + "/".join(added))
    hb, ha = headers(before), headers(after)
    gone = rule_engine.removed_declarations(hb, ha, errors)   # except names Lean says are already declared
    if gone:
        out.append("removes or renames declaration(s) " + ", ".join(gone[:3]))
    if not allow_statement_changes:
        changed = [n for n in hb if n in ha and ha[n] != hb[n]]
        if changed:
            out.append("changes the statement of " + ", ".join(changed[:3]))
    return out


def evaluate(files: list[LabFile], ruleset: Path, checker: Checker, *, allow_statement_changes: bool = True) -> dict:
    """Effect of `ruleset` on the bucket relative to the files' current state (compiles changed files only)."""
    texts = {f.module: apply_rules_to(f, ruleset) for f in files}
    changed = [f for f in files if texts[f.module] != f.text]
    ev = {"changed": len(changed), "fixed": [], "broke": [], "removed": 0, "added": 0,
          "new_errors": [], "after": {}, "unsafe": []}
    for f in changed:
        why = unsafe_changes(f.text, texts[f.module], allow_statement_changes=allow_statement_changes,
                             errors=f.errors_orig + f.errors)
        if why:
            ev["unsafe"].append(f"{f.module}: {'; '.join(why)}")
    if ev["unsafe"]:                  # not compiled: rejected whatever Lean says
        ev["accept"] = False
        return ev
    results = checker.check_many([(f.module, texts[f.module]) for f in changed])
    for f, (ok, errs) in zip(changed, results):
        ev["after"][f.module] = (texts[f.module], ok, errs)
        if ok and not f.ok:
            ev["fixed"].append(f.module)
        if f.ok and not ok:
            ev["broke"].append(f.module)
        before = collections.Counter(error_key(e) for e in (f.errors if not f.ok else []))
        after = collections.Counter(error_key(e) for e in (errs if not ok else []))
        ev["removed"] += sum((before - after).values())
        ev["added"] += sum((after - before).values())
        for k in (after - before):
            if len(ev["new_errors"]) < 5:
                ev["new_errors"].append(f"{f.module}: {next(e for e in errs if error_key(e) == k)[:300]}")
    ev["accept"] = bool(changed) and not ev["broke"] and (bool(ev["fixed"]) or ev["removed"] > ev["added"])
    return ev


def adopt(files: list[LabFile], ev: dict) -> None:
    for f in files:
        if f.module in ev["after"]:
            f.text, f.ok, f.errors = ev["after"][f.module]


# ---------------------------------------------------------------- prompts

SYSTEM = (
    "You write deterministic rewrite rules that upgrade Lean 4 / Mathlib code from {from_v} to {to_v}. "
    "The rules are applied to every file that fails to compile under {to_v}, so a rule must capture the "
    "general cause of an error, never patch one file.\n\n"
    "Reply with ONLY a JSON object with any of these keys:\n"
    '- "renames": [{{"old": "Old.Name", "new": "New.Name"}}]: rename a constant wherever it is used '
    "(whole identifiers outside comments and strings).\n"
    '- "modules": [{{"old": "Mathlib.Old.Module", "new": "Mathlib.New.Module"}}]: rewrite an import.\n'
    '- "custom_rules": [{{"id": "short_name", "kind": "regex" or "error_regex", "error_pattern": "regex '
    'matched against the compiler errors (error_regex only)", "pattern": "Python regex on the code", '
    '"replacement": "re.sub replacement", "note": "why"}}]: applied outside comments; an error_regex rule '
    "only runs on files whose errors match error_pattern.\n"
    "Rules must keep every declaration of a file and its statement (never delete, rename or comment out a "
    "theorem/def, never weaken a statement) and must not add sorry/admit/axiom/native_decide; such rules "
    "are rejected. Prefer renames and modules. Only use names that exist in {to_v} (candidates are listed "
    "when known). "
    "Keep regexes narrow so they cannot change unrelated code. If no general rule can fix the group, "
    "reply {{}}."
)


def _snippet(text: str, line: int | None) -> str:
    lines = text.split("\n")
    if not line:
        line = 1
    a, b = max(0, line - 1 - SNIPPET), min(len(lines), line + SNIPPET)
    w = len(str(b))
    return "\n".join(f"{i + 1:>{w}}| {lines[i]}" for i in range(a, b))


def build_messages(key: str, group: list[LabFile], names: NameIndex, hints: dict, from_v: str, to_v: str) -> list[dict]:
    parts = [f"Error group (in {len(group)} broken file(s) of this bucket):\n`{key}`\n"]
    missing = missing_name(key)
    if missing:
        last = missing.rsplit(".", 1)[-1]
        hint = hints.get(missing) or hints.get(last)
        cands = names.candidates(missing)
        if hint:
            parts.append(f"Mathlib commit that removed `{missing}`: {hint}\n")
        if cands:
            parts.append(f"Declarations that exist in {to_v} with similar names:\n"
                         + "\n".join(f"- {c}  ({names.module.get(c, '?')})" for c in cands) + "\n")
        elif names.module:
            parts.append(f"No declaration with a similar name exists in {to_v}.\n")
    for i, f in enumerate(group[:MAX_EXAMPLES], 1):
        err = next((e for e in f.errors if error_key(e) == key), f.errors[0] if f.errors else "")
        parts.append(f"Example {i}: {f.module}\nError: {err[:700]}\nCode (after the current rules):\n```lean\n"
                     f"{_snippet(f.text, error_line(err))}\n```\n")
    return [{"role": "system", "content": SYSTEM.format(from_v=from_v, to_v=to_v)},
            {"role": "user", "content": "\n".join(parts)}]


def feedback(ev: dict | None, problem: str = "") -> str:
    if problem:
        return f"Those rules were not used: {problem}. Propose different rules, or reply {{}}."
    if ev.get("unsafe"):
        return ("Those rules were NOT kept: a rule must keep every declaration and its statement (only Mathlib "
                "renames may touch statements) and must not add sorry/admit/axiom/native_decide. They did:\n"
                + "\n".join(ev["unsafe"][:5]) + "\nPropose different rules, or reply {}.")
    msg = (f"Those rules changed {ev['changed']} file(s): fixed {len(ev['fixed'])}, broke {len(ev['broke'])} that "
           f"compiled, removed {ev['removed']} error(s) and caused {ev['added']} new one(s). They were NOT kept "
           "(a rule must break nothing and fix files or remove more errors than it causes).")
    if not ev["changed"]:
        msg += " They did not change any file of the group: check the pattern against the code shown."
    if ev["new_errors"]:
        msg += "\nNew errors:\n" + "\n".join(ev["new_errors"])
    return msg + "\nPropose different rules, or reply {}."


# ---------------------------------------------------------------- lab

class Lab:
    def __init__(self, args, *, pool=None, client=None):
        self.args = args
        self.run_dir = Path(args.run_dir)
        self.dir = Path(args.lab or self.run_dir / "lab")
        self.dir.mkdir(parents=True, exist_ok=True)
        self.state = self._load_state()
        rules_ref = REPO / "rules" / f"{args.from_v}-{args.to_v}"
        self.names = NameIndex(rules_ref / f"decl2mod-{args.to_v}.tsv.gz")
        self.hints = load_removal_hints(rules_ref)
        self.client = client or llm_api.LLMClient(llm_api.load_endpoint(args.secrets, args.profile))
        self.pool = pool or self._make_pool()
        self.checker = Checker(self.pool, self.dir / "cache.jsonl", args.timeout, args.jobs)
        self.sources = Sources(Path(args.src), getattr(args, "sqsh_prefix", ""))

    def _load_state(self) -> dict:
        p = self.dir / STATE
        if p.is_file():
            return json.loads(p.read_text(encoding="utf-8"))
        runs = sorted((self.run_dir / "rulesets").glob("r_*"))
        while not runs and self.args.watch:          # started together with the streamer: wait for its r_000
            time.sleep(min(self.args.poll, 10.0))
            runs = sorted((self.run_dir / "rulesets").glob("r_*"))
        if not runs:
            raise FileNotFoundError(f"no ruleset in {self.run_dir / 'rulesets'}: start the streamer first")
        start = self.dir / "rulesets" / "l_000"
        shutil.rmtree(start, ignore_errors=True)
        shutil.copytree(runs[-1], start, ignore=shutil.ignore_patterns("__pycache__"))
        return {"current": "rulesets/l_000", "n": 0, "taken": [], "buckets": 0, "from_run_ruleset": runs[-1].name}

    def _save_state(self):
        tmp = self.dir / (STATE + ".partial")
        tmp.write_text(json.dumps(self.state) + "\n", encoding="utf-8")
        tmp.replace(self.dir / STATE)

    def _make_pool(self):
        a = self.args
        lean, env = lean_worker_pool.resolve_lean_env(Path(a.new_ws), str(self.run_dir / "build_new"))
        if a.stage_dir:
            lean, env = lean_stage.stage_env(lean, env, Path(a.stage_dir), keep=[str(self.run_dir / "build_new")],
                                             cwd=Path(a.new_ws))
        return lean_worker_pool.LeanWorkerPool(Path(a.new_ws), a.workers, lean_bin=lean, env=env,
                                               memory_mb=a.worker_memory_mb, threads=a.worker_threads)

    @property
    def current(self) -> Path:
        return self.dir / self.state["current"]

    def _publish(self, cand: Path) -> Path:
        self.state["n"] += 1
        name = f"l_{self.state['n']:03d}"
        dst = self.dir / "rulesets" / name
        shutil.rmtree(dst, ignore_errors=True)
        shutil.copytree(cand, dst)
        self.state["current"] = f"rulesets/{name}"
        # LAB/current: what the streamer picks up (--watch-ruleset); VERSION is written last.
        tmp, cur, old = self.dir / "current.partial", self.dir / "current", self.dir / "current.old"
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.copytree(dst, tmp)
        (tmp / "VERSION").write_text(name + "\n", encoding="utf-8")
        shutil.rmtree(old, ignore_errors=True)
        if cur.exists():
            cur.rename(old)
        tmp.rename(cur)
        shutil.rmtree(old, ignore_errors=True)
        self._save_state()
        return dst

    def _log(self, name: str, rec: dict):
        with (self.dir / name).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    # one bucket ---------------------------------------------------------
    def run_bucket(self, recs: list[dict]) -> dict:
        a = self.args
        b_name = f"bucket_{self.state['buckets'] + 1:03d}"
        files, unreadable = [], []
        for r in recs:
            try:
                files.append(LabFile(r, self.sources.read(r["path"])))
            except (OSError, KeyError, UnicodeDecodeError) as exc:
                unreadable.append(r["module"])
                log_line("rule_lab", f"[{b_name}] cannot read {r.get('path')}: {exc}")
        if not files:
            raise RuntimeError(f"none of the {len(recs)} files of the bucket can be read from {self.sources.src}; "
                               "check --src (it must be the streamer's --src)")
        # Unreadable files stay taken (retrying would fail the same way); they are listed in the state.
        self.state.setdefault("unreadable", []).extend(unreadable)
        ev0 = evaluate(files, self.current, self.checker)     # the files under the lab's current rules
        adopt(files, ev0)
        start_ok = sum(f.ok for f in files)
        log_line("rule_lab", f"[{b_name}] {len(files)} files, {start_ok} already compile with "
                             f"{self.state['current'].split('/')[-1]}")
        tries: collections.Counter = collections.Counter()
        rows = []
        for rnd in range(1, a.rounds + 1):
            groups: dict[str, list[LabFile]] = collections.defaultdict(list)
            for f in files:
                if not f.ok:
                    for k in dict.fromkeys(error_key(e) for e in f.errors):
                        groups[k].append(f)
            ranked = [k for k in sorted(groups, key=lambda k: (-len(groups[k]), k)) if tries[k] < a.attempts]
            if not ranked:
                break
            progress = False
            for key in ranked[: a.groups_per_round]:
                # files fixed by rules kept earlier in this round, or whose errors changed, drop out
                group = [f for f in groups[key] if not f.ok and any(error_key(e) == key for e in f.errors)]
                if not group:
                    continue
                msgs = build_messages(key, group, self.names, self.hints, a.from_v, a.to_v)
                while tries[key] < a.attempts:
                    tries[key] += 1
                    row = {"bucket": b_name, "round": rnd, "group": key, "files": len(group), "attempt": tries[key]}
                    rows.append(row)
                    try:
                        resp = self.client.chat(msgs)
                        content = resp["content"]
                        self._log("llm_logs.jsonl", {"bucket": b_name, "group": key, "request": msgs,
                                                     "response": content, **{k: resp.get(k) for k in (
                                                         "prompt_tokens", "completion_tokens", "cost_usd",
                                                         "latency_s", "finish_reason")}})
                        row["cost_usd"] = resp.get("cost_usd", 0.0)
                        proposal = llm_api.extract_json_payload(content) if content.strip() else {}
                    except Exception as exc:   # network / unparseable reply
                        row["decision"] = f"llm_error: {type(exc).__name__}: {exc}"[:200]
                        self._log("attempts.jsonl", row)
                        if isinstance(exc, llm_api.LLMError) and not getattr(exc, "retryable", True):
                            tries[key] = a.attempts
                        continue
                    if not isinstance(proposal, dict) or not any(proposal.get(k) for k in (
                            "renames", "modules", "custom_rules", "arg_rules", "custom_fixers_py")):
                        row["decision"] = "no_rule"        # the model says no general rule fits
                        self._log("attempts.jsonl", row)
                        tries[key] = a.attempts
                        break
                    cand = self.dir / "candidate"
                    try:
                        built = rule_engine.clone_and_extend_ruleset(self.current, cand, proposal)
                    except Exception as exc:
                        built = {"added": {}, "error": str(exc)}
                    row["added"] = {k: v for k, v in built["added"].items() if v}
                    if not row["added"]:
                        problem = built.get("error") or "no valid rule (malformed, unsafe regex, or already present)"
                        row["decision"] = "invalid"
                        self._log("attempts.jsonl", row)
                        msgs = msgs + [{"role": "assistant", "content": content},
                                       {"role": "user", "content": feedback(None, problem)}]
                        continue
                    renames_only = not any(proposal.get(k) for k in ("custom_rules", "arg_rules", "custom_fixers_py"))
                    ev = evaluate(files, cand, self.checker, allow_statement_changes=renames_only)
                    row.update(changed=ev["changed"], fixed=len(ev["fixed"]), broke=len(ev["broke"]),
                               errors_removed=ev["removed"], errors_added=ev["added"],
                               decision="kept" if ev["accept"] else ("unsafe" if ev["unsafe"] else "rejected"),
                               proposal=proposal, **({"unsafe": ev["unsafe"][:5]} if ev["unsafe"] else {}))
                    if ev["accept"]:
                        adopt(files, ev)
                        new = self._publish(cand)
                        row["ruleset"] = new.name
                    self._log("attempts.jsonl", row)
                    if ev["accept"]:
                        log_line("rule_lab", f"[{b_name}] kept rules for `{key[:70]}`: fixed {len(ev['fixed'])}, "
                                             f"errors -{ev['removed']}/+{ev['added']} -> {new.name}")
                        progress = True
                        break
                    msgs = msgs + [{"role": "assistant", "content": content},
                                   {"role": "user", "content": feedback(ev)}]
            if not progress:
                break
        shutil.rmtree(self.dir / "candidate", ignore_errors=True)
        end_ok = sum(f.ok for f in files)
        self.state["buckets"] += 1
        self.state["taken"].extend(f["module"] for f in recs)
        self._save_state()
        summary = {"bucket": b_name, "files": len(files), "compiled_before": start_ok, "compiled_after": end_ok,
                   "ruleset": self.state["current"].split("/")[-1], "attempts": len(rows),
                   "kept": sum(1 for r in rows if r.get("decision") == "kept"),
                   "cost_usd": round(sum(r.get("cost_usd") or 0.0 for r in rows), 4),
                   "lean_calls": self.checker.calls}
        self._log("buckets.jsonl", summary)
        print_table(b_name, rows, summary)
        return summary

    # the loop -----------------------------------------------------------
    def run(self) -> list[dict]:
        a = self.args
        started = time.time()
        done = []
        while True:
            taken = set(self.state["taken"])
            waiting = [r for r in load_bucket(self.run_dir) if r["module"] not in taken]
            summary = self.run_dir / "run_summary.json"
            streamer_done = summary.is_file() and summary.stat().st_mtime >= started
            if len(waiting) >= a.bucket_size or (waiting and (streamer_done or a.flush)):
                done.append(self.run_bucket(waiting[: a.bucket_size]))
                continue
            if not a.watch or streamer_done:
                return done
            time.sleep(a.poll)


def print_table(b_name: str, rows: list[dict], summary: dict):
    print(f"\n{b_name}: {summary['files']} files, compiling {summary['compiled_before']} -> "
          f"{summary['compiled_after']} with {summary['ruleset']}, {summary['kept']} rule set(s) kept, "
          f"${summary['cost_usd']}")
    print(f"  {'group':<60} {'files':>5} {'try':>3} {'decision':<10} {'chg':>4} {'fix':>4} {'brk':>4} {'err-/+':>8}")
    for r in rows:
        er = f"-{r['errors_removed']}/+{r['errors_added']}" if "errors_removed" in r else ""
        print(f"  {r['group'][:60]:<60} {r['files']:>5} {r['attempt']:>3} {str(r.get('decision', ''))[:10]:<10} "
              f"{r.get('changed', ''):>4} {r.get('fixed', ''):>4} {r.get('broke', ''):>4} {er:>8}")
    sys.stdout.flush()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--run-dir", type=Path, required=True, help="OUT of the streamer (rule_gen_loop.py --no-llm)")
    ap.add_argument("--src", type=Path, required=True, help="Formalpedia tree or .sqsh (same as the streamer's --src)")
    ap.add_argument("--sqsh-prefix", default="")
    ap.add_argument("--new-ws", type=Path, required=True, help="Lake workspace of the target version")
    ap.add_argument("--lab", type=Path, default=None, help="Lab directory (default RUN_DIR/lab)")
    ap.add_argument("--from", dest="from_v", default="v4.33.1")
    ap.add_argument("--to", dest="to_v", default="v4.34.0")
    ap.add_argument("--secrets", type=Path, default=REPO / "secrets.json")
    ap.add_argument("--profile", default="rule_gen", help="secrets.json profile of the rule-writing model")
    ap.add_argument("--bucket-size", type=int, default=100, help="Broken files per bucket (b)")
    ap.add_argument("--rounds", type=int, default=5, help="Max rounds over the error groups per bucket")
    ap.add_argument("--groups-per-round", type=int, default=10, help="Largest error groups tried per round")
    ap.add_argument("--attempts", type=int, default=3, help="LLM proposals per error group per bucket")
    ap.add_argument("--watch", action="store_true", help="Keep waiting for new buckets until the streamer finishes")
    ap.add_argument("--flush", action="store_true", help="Also take a bucket smaller than --bucket-size")
    ap.add_argument("--poll", type=float, default=120.0, help="Seconds between bucket checks with --watch")
    ap.add_argument("--workers", type=int, default=2, help="Lean workers")
    ap.add_argument("-j", "--jobs", type=int, default=0, help="Parallel compiles (default: --workers)")
    ap.add_argument("--worker-memory-mb", type=int, default=0)
    ap.add_argument("--worker-threads", type=int, default=0)
    ap.add_argument("--stage-dir", type=Path, default=None)
    ap.add_argument("--timeout", type=int, default=600)
    args = ap.parse_args()
    args.jobs = args.jobs or args.workers
    lab = Lab(args)
    try:
        lab.run()
    finally:
        lab.pool.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
