#!/usr/bin/env python3
"""Hybrid ruleset engine for iterative rule generation (JSONL rules + custom regex/Python fixers).

A ruleset directory r_i contains:
  - standard apply_rules.py files: versions.json, renames.jsonl, modules.jsonl,
    binder_changes.jsonl, arg_rules.jsonl
  - custom_rules.jsonl: regex / error_regex rewrite rules induced by the LLM
  - custom_fixers.py / custom_fixers_NNN.py (optional): deterministic Python fixers
    `apply_fixers(src, errors)`, applied in sorted order (earlier accepted fixers persist).

LLM-written code is untrusted: fixers always run in an isolated subprocess (`python -I`, scrubbed
environment, timeout). LLM-written regexes run in-process with a timeout when the optional `regex`
module is installed, otherwise in the same kind of isolated subprocess.
"""
import importlib.util
import json
import os
import re
import shutil
import threading
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))
import apply_rules

MAX_RULESET_BYTES = 48_000_000  # strictly < 50 MB
FIXER_TIMEOUT_S = float(os.environ.get("RULE_ENGINE_FIXER_TIMEOUT_S", "30"))
REGEX_TIMEOUT_S = float(os.environ.get("RULE_ENGINE_REGEX_TIMEOUT_S", "10"))
REGEX_SANITY_TIMEOUT_S = 3.0
# Probe strings used to reject catastrophic-backtracking patterns before they enter a ruleset.
_REGEX_PROBES = (
    "theorem foo (a b : Nat) : a + b = b + a := by\n  simp [Nat.add_comm]\n",
    "a" * 40 + "!", " " * 40 + "x", "(" * 30 + "x", "\n" * 30 + "!",
)
_SAFE_ENV_KEYS = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TEMP", "TMP", "SYSTEMROOT")

try:  # Optional dependency: supports per-call regex timeouts.
    import regex as _regex_mod  # type: ignore
except ImportError:  # pragma: no cover - depends on environment
    _regex_mod = None

# Executed with `python -I -c`; argv[1] is this directory. Fixer prints go to stderr so stdout is pure JSON.
_ISOLATED_RUNNER = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
real_out = sys.stdout
sys.stdout = sys.stderr
data = json.loads(sys.stdin.read())
import rule_engine
res = rule_engine._isolated_entry(data)
real_out.write(json.dumps(res, default=str))
real_out.flush()
"""


def init_ruleset(out_dir: Path, *, mode: str = "empty", from_v: str = "v4.33.1",
                 to_v: str = "v4.34.0", base_rules_dir: Path | None = None) -> Path:
    """Initialize r_0 in out_dir as 'empty', 'auto' (Mathlib-mined), or 'full'."""
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if mode in ("auto", "full"):
        src = base_rules_dir or (REPO / "rules" / f"{from_v}-{to_v}")
        if not src.is_dir():
            raise FileNotFoundError(f"Base ruleset not found for mode={mode}: {src}")
        keep = None if mode == "full" else {
            "renames.jsonl", "modules.jsonl", "binder_changes.jsonl",
            "names-new.txt.gz", f"imports-{from_v}.json", f"imports-{to_v}.json", "versions.json",
        }
        for item in src.iterdir():
            if item.is_file() and (keep is None or item.name in keep):
                shutil.copy2(item, out_dir / item.name)
    for fname in ("renames.jsonl", "modules.jsonl", "binder_changes.jsonl", "arg_rules.jsonl", "custom_rules.jsonl"):
        p = out_dir / fname
        if not p.exists():
            p.write_text("", encoding="utf-8")
    vpath = out_dir / "versions.json"
    if not vpath.exists():
        vpath.write_text(json.dumps({"from": from_v, "to": to_v}, indent=2) + "\n", encoding="utf-8")
    return out_dir


def load_custom_rules(ruleset_dir: Path) -> list[dict]:
    p = ruleset_dir / "custom_rules.jsonl"
    if not p.is_file():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


def _apply_regex_outside_comments(src: str, pattern, replacement: str,
                                  timeout_kw: dict | None = None) -> tuple[str, int]:
    rx = re.compile(pattern, re.M) if isinstance(pattern, str) else pattern
    kw = timeout_kw or {}
    out, last, count = [], 0, 0
    for s, e in apply_rules.code_spans(src):
        for m in rx.finditer(src, s, e, **kw):
            out.append(src[last:m.start()])
            out.append(m.expand(replacement))
            last = m.end()
            count += 1
    out.append(src[last:])
    return "".join(out), count


def _custom_rules_pass(text: str, rules: list[dict], errs_joined: str, *,
                       rx_mod=re, timeout: float | None = None) -> tuple[str, list[dict]]:
    """Apply regex / error_regex custom rules. With the `regex` module, each match call is time-bounded."""
    kw = {"timeout": timeout} if (timeout is not None and rx_mod is not re) else {}
    edits: list[dict] = []
    for cr in rules:
        kind = cr.get("kind", "regex")
        pat, rep = cr.get("pattern"), cr.get("replacement")
        if not isinstance(pat, str) or not isinstance(rep, str):
            continue
        rid = cr.get("id", pat[:40])
        try:
            if kind == "error_regex":
                ep = cr.get("error_pattern", "")
                if not ep or not rx_mod.compile(ep).search(errs_joined, **kw):
                    continue
            new_text, hits = _apply_regex_outside_comments(text, rx_mod.compile(pat, rx_mod.M), rep, kw)
        except TimeoutError:
            edits.append({"kind": "custom_rule_error", "id": rid, "error": "regex timeout"})
            continue
        except Exception:  # bad pattern / bad group reference in LLM-written rule -> skip it
            continue
        if hits and new_text != text:
            text = new_text
            edits.append({"kind": kind, "id": rid, "hits": hits})
    return text, edits


def list_fixer_scripts(ruleset_dir: Path) -> list[Path]:
    """Legacy custom_fixers.py first, then numbered custom_fixers_NNN.py in order of acceptance."""
    out = []
    legacy = ruleset_dir / "custom_fixers.py"
    if legacy.is_file():
        out.append(legacy)
    out.extend(sorted(p for p in ruleset_dir.glob("custom_fixers_*.py") if p.is_file()))
    return out


def _run_fixer_scripts_inproc(scripts: list[str], src: str, errors: list[str]) -> tuple[str, list[dict]]:
    """Runs ONLY inside the isolated child process."""
    text, edits = src, []
    for i, path in enumerate(scripts):
        try:
            spec = importlib.util.spec_from_file_location(f"custom_fixers_mod_{i}", path)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            fn = getattr(mod, "apply_fixers", None)
            if not callable(fn):
                continue
            res = fn(text, errors)
            if isinstance(res, tuple) and len(res) == 2 and isinstance(res[0], str):
                if res[0] != text:
                    text = res[0]
                    fx = [e if isinstance(e, dict) else {"kind": "custom_fixers", "detail": str(e)}
                          for e in (res[1] or [])]
                    edits.extend(fx or [{"kind": "custom_fixers", "script": Path(path).name}])
        except BaseException as exc:  # includes SystemExit from LLM-written code
            edits.append({"kind": "custom_fixers_error", "script": Path(path).name,
                          "error": f"{type(exc).__name__}: {exc}"[:300]})
    return text, edits


def _isolated_entry(data: dict) -> dict:
    """Entry point executed inside the isolated child process."""
    if data.get("op") == "fixers":
        text, edits = _run_fixer_scripts_inproc(data["scripts"], data["src"], data.get("errors") or [])
    else:
        text, edits = _custom_rules_pass(data["src"], data["rules"], data.get("errs_joined", ""))
    return {"text": text, "edits": edits}


def _scrubbed_env() -> dict:
    return {k: os.environ[k] for k in _SAFE_ENV_KEYS if k in os.environ}


def _run_isolated(payload: dict, timeout: float) -> tuple[dict | None, str | None]:
    """Run `_isolated_entry(payload)` in `python -I` with a scrubbed env (no API keys) and a timeout."""
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", _ISOLATED_RUNNER, str(HERE)],
            input=json.dumps(payload), capture_output=True, text=True,
            timeout=timeout, env=_scrubbed_env(), cwd=tempfile.gettempdir(),
        )
    except subprocess.TimeoutExpired:
        return None, f"timeout after {timeout}s"
    except OSError as exc:
        return None, f"spawn failed: {exc}"
    if proc.returncode != 0:
        return None, f"exit {proc.returncode}: {proc.stderr.strip()[-300:]}"
    try:
        res = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None, "invalid JSON from isolated runner"
    if not isinstance(res, dict) or not isinstance(res.get("text"), str):
        return None, "malformed result from isolated runner"
    return res, None


def _run_custom_fixer_scripts(scripts: list[Path], src: str, errors: list[str],
                              timeout: float = FIXER_TIMEOUT_S) -> tuple[str, list[dict]]:
    """Run fixer scripts sequentially in an isolated subprocess; on failure return src unchanged."""
    res, err = _run_isolated(
        {"op": "fixers", "scripts": [str(p) for p in scripts], "src": src, "errors": [str(e) for e in errors]},
        timeout,
    )
    if res is None:
        return src, [{"kind": "custom_fixers_error", "error": err}]
    edits = [e for e in res.get("edits") or [] if isinstance(e, dict)]
    return res["text"], edits


def _apply_custom_rules_guarded(text: str, rules: list[dict], errs_joined: str,
                                timeout: float = REGEX_TIMEOUT_S) -> tuple[str, list[dict]]:
    if not rules:
        return text, []
    if _regex_mod is not None:
        return _custom_rules_pass(text, rules, errs_joined, rx_mod=_regex_mod, timeout=timeout)
    res, err = _run_isolated({"op": "custom_rules", "src": text, "rules": rules, "errs_joined": errs_joined},
                             timeout)
    if res is None:
        return text, [{"kind": "custom_rule_error", "error": err}]
    return res["text"], [e for e in res.get("edits") or [] if isinstance(e, dict)]


def regex_rule_is_sane(rule: dict, timeout: float = REGEX_SANITY_TIMEOUT_S) -> bool:
    """Reject patterns that fail to compile or blow up (timeout) on adversarial probe strings."""
    pats = [rule.get("pattern")] + ([rule["error_pattern"]] if rule.get("error_pattern") else [])
    try:
        for p in pats:
            re.compile(p)
    except (re.error, TypeError):
        return False
    rules = [{**rule, "kind": "regex"}]
    if rule.get("error_pattern"):
        rules.append({"kind": "regex", "pattern": rule["error_pattern"], "replacement": ""})
    _, edits = _apply_custom_rules_guarded("\n".join(_REGEX_PROBES), rules, "", timeout=timeout)
    return not any(e.get("kind") == "custom_rule_error" for e in edits)


_RULES_CACHE: dict = {}
_RULES_CACHE_LOCK = threading.Lock()


def _rules_for(ruleset_dir: Path):
    """Loaded JSONL rules of a ruleset dir, cached until a file in it changes (name, size, mtime)."""
    d = Path(ruleset_dir)
    sig = tuple(sorted((p.name, st.st_size, st.st_mtime_ns)
                       for p in d.iterdir() if p.is_file() for st in [p.stat()]))
    key = (str(d.resolve()), sig)
    with _RULES_CACHE_LOCK:
        rules = _RULES_CACHE.get(key)
    if rules is None:
        rules = apply_rules.Rules(str(d), {"removed_alias", "new_deprecation", "type_match"})
        with _RULES_CACHE_LOCK:
            if len(_RULES_CACHE) >= 8:
                _RULES_CACHE.clear()
            _RULES_CACHE[key] = rules
    return rules


def apply_ruleset(src: str, ruleset_dir: Path, errors: list[str] | None = None) -> tuple[str, list[dict], list[dict]]:
    """Apply standard JSONL rules + custom_rules.jsonl + optional isolated custom fixers.

    Failures of LLM-written code are recorded as `custom_rule_error` / `custom_fixers_error` edits
    and leave the text unchanged.
    """
    text, edits, amb = apply_rules.apply(src, _rules_for(ruleset_dir))
    errs_joined = "\n".join(str(e) for e in (errors or ()))

    text, cr_edits = _apply_custom_rules_guarded(text, load_custom_rules(ruleset_dir), errs_joined)
    edits.extend(cr_edits)

    scripts = list_fixer_scripts(ruleset_dir)
    if scripts:
        new_text, fx_edits = _run_custom_fixer_scripts(scripts, text, [str(e) for e in (errors or [])])
        if new_text != text:
            text = new_text
            edits.extend(fx_edits or [{"kind": "custom_fixers"}])
        else:
            edits.extend(e for e in fx_edits if e.get("kind") == "custom_fixers_error")

    return text, edits, amb


_DUP_DECL = re.compile(r"`([^`]+)`[^`\n]*has already been declared")


def clashing_names(errors) -> set[str]:
    """Last name components of the declarations Lean reports as `X` has already been declared (the
    library now has X, so the file's own copy must go or be renamed)."""
    return {m.group(1).removeprefix("_root_.").split(".")[-1]
            for e in errors or () for m in _DUP_DECL.finditer(str(e))}


def removed_declarations(before_headers: dict, after_headers: dict, errors=None) -> list[str]:
    """Declarations of `before` missing from `after`, except those Lean reported as already declared."""
    allowed = clashing_names(errors)
    return [n for n in before_headers if n not in after_headers
            and n.removeprefix("_root_.").split(".")[-1] not in allowed]


def rewrite_problems(src: str, base: str, text: str, errors=None) -> list[str]:
    """Why `text` (the full ruleset's output) may not be published for `src`, given `base` (the output of
    the standard rename/module rules alone): it adds sorry & co. (reward.FORBIDDEN), or the custom rules
    remove/rename a declaration or change a statement. Statements may change through the standard rules
    only (renamed Mathlib names appear in statements); compiling is not enough, since deleting a theorem
    or adding a hypothesis also 'fixes' a file. A declaration may be removed or renamed only if `errors`
    (Lean's errors for `src`) say its name `has already been declared`: the library now provides it."""
    from reward import forbidden_counts, headers
    out = []
    fb, fa = forbidden_counts(src), forbidden_counts(text)
    added = [w for w in fb if fa[w] > fb[w]]
    if added:
        out.append("adds " + "/".join(added))
    if text != base:
        hb, ht = headers(base), headers(text)
        gone = removed_declarations(hb, ht, errors)
        if gone:
            out.append("removes or renames declaration(s) " + ", ".join(gone[:3]))
        changed = [n for n in hb if n in ht and ht[n] != hb[n]]
        if changed:
            out.append("changes the statement of " + ", ".join(changed[:3]))
    return out


def safe_apply_ruleset(src: str, ruleset_dir: Path, errors: list[str] | None = None
                       ) -> tuple[str, list[dict], list[str]]:
    """apply_ruleset, but never returns a rewrite that rewrite_problems() objects to: it then falls back
    to the standard rules' output (or to `src` if even that adds a forbidden construct).
    Returns (text, edits, problems); problems is empty when the full output was kept."""
    text, edits, _ = apply_ruleset(src, ruleset_dir, errors)
    if text == src:
        return text, edits, []
    base, base_edits, _ = apply_rules.apply(src, _rules_for(ruleset_dir))
    problems = rewrite_problems(src, base, text, errors)
    if not problems:
        return text, edits, []
    if rewrite_problems(src, base, base, errors):
        return src, [], problems
    return base, list(base_edits), problems


def ruleset_summary(ruleset_dir: Path) -> dict:
    counts = {}
    total_bytes = 0
    for p in sorted(ruleset_dir.iterdir()):
        if p.is_file():
            total_bytes += p.stat().st_size
            if p.suffix == ".jsonl":
                counts[p.name] = sum(1 for l in p.read_text(encoding="utf-8").splitlines() if l.strip())
    return {
        "dir": str(ruleset_dir),
        "bytes": total_bytes,
        "under_50mb": total_bytes < MAX_RULESET_BYTES,
        "counts": counts,
        "has_custom_fixers_py": bool(list_fixer_scripts(ruleset_dir)),
        "custom_fixer_scripts": [p.name for p in list_fixer_scripts(ruleset_dir)],
    }


def _dedup_append_jsonl(path: Path, new_rows: list[dict], key_fn) -> int:
    seen = set()
    existing = []
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            k = key_fn(row)
            if k not in seen:
                seen.add(k)
                existing.append(row)
    added = 0
    for row in new_rows:
        k = key_fn(row)
        if k not in seen:
            seen.add(k)
            existing.append(row)
            added += 1
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in existing), encoding="utf-8")
    return added


def clone_and_extend_ruleset(prev_dir: Path, next_dir: Path, proposal: dict) -> dict:
    """Copy prev_dir to next_dir and append validated rules from an LLM proposal."""
    if next_dir.exists():
        shutil.rmtree(next_dir)
    shutil.copytree(prev_dir, next_dir)

    added = {}
    if proposal.get("renames"):
        rows = [
            {"old": r["old"], "new": r["new"], "kind": r.get("kind", "removed_alias")}
            for r in proposal["renames"] if isinstance(r, dict) and r.get("old") and r.get("new")
        ]
        added["renames"] = _dedup_append_jsonl(next_dir / "renames.jsonl", rows, lambda r: (r["old"], r["new"]))
    if proposal.get("modules"):
        rows = [
            {"old": r["old"], "new": r["new"]}
            for r in proposal["modules"] if isinstance(r, dict) and r.get("old") and r.get("new")
        ]
        added["modules"] = _dedup_append_jsonl(next_dir / "modules.jsonl", rows, lambda r: (r["old"], r["new"]))
    if proposal.get("arg_rules"):
        rows = [r for r in proposal["arg_rules"] if isinstance(r, dict) and r.get("old") and r.get("kind")]
        added["arg_rules"] = _dedup_append_jsonl(
            next_dir / "arg_rules.jsonl", rows, lambda r: (r["old"], r["kind"]),
        )
    if proposal.get("custom_rules"):
        valid = []
        for r in proposal["custom_rules"]:
            if not isinstance(r, dict) or not r.get("pattern") or r.get("replacement") is None:
                continue
            if not regex_rule_is_sane(r):
                continue
            valid.append({
                "id": r.get("id") or r["pattern"][:40],
                "kind": r.get("kind", "regex"),
                **({"error_pattern": r["error_pattern"]} if r.get("error_pattern") else {}),
                "pattern": r["pattern"],
                "replacement": r["replacement"],
                **({"note": r["note"]} if r.get("note") else {}),
            })
        added["custom_rules"] = _dedup_append_jsonl(
            next_dir / "custom_rules.jsonl", valid, lambda r: (r["kind"], r.get("error_pattern", ""), r["pattern"]),
        )
    if isinstance(proposal.get("custom_fixers_py"), str) and proposal["custom_fixers_py"].strip():
        code = proposal["custom_fixers_py"]
        compile(code, "custom_fixers.py", "exec")  # syntax-check before writing (never exec'd here)
        # Keep earlier accepted fixers: each accepted fixer gets the next numbered module.
        n = len(list(next_dir.glob("custom_fixers_*.py"))) + 1
        while (next_dir / f"custom_fixers_{n:03d}.py").exists():
            n += 1
        (next_dir / f"custom_fixers_{n:03d}.py").write_text(code, encoding="utf-8")
        added["custom_fixers_py"] = 1

    summary = ruleset_summary(next_dir)
    if not summary["under_50mb"]:
        raise ValueError(f"Ruleset {next_dir} exceeded 50MB limit: {summary['bytes']} bytes")
    return {"added": added, "summary": summary}


_ATOM_KEYS = ("renames", "modules", "arg_rules", "custom_rules")


def _merge_atoms(atoms: list[tuple[str, dict]]) -> dict:
    merged: dict = {k: [] for k in _ATOM_KEYS}
    for kind, single in atoms:
        if kind == "custom_fixers_py":
            merged["custom_fixers_py"] = single["custom_fixers_py"]
        else:
            merged[kind].extend(single[kind])
    return merged


def ab_filter_rules(prev_dir: Path, candidate_dir: Path, proposal: dict, *,
                    verify_fn, failing_samples: list[dict],
                    regression_samples: list[dict]) -> dict:
    """Accept the proposed ruleset only if it raises the resolution rate of the A/B sample set.

    `verify_fn(module, source_text) -> (ok: bool, errors: list[str])`

    Sample set = failing_samples (this batch's broken files) + regression_samples (files that passed
    in earlier batches). Resolution rate of a ruleset = share of the sample set that compiles after the
    ruleset is applied to each sample's ORIGINAL source (exactly what a real run feeds `apply_ruleset`).

    The candidate = r_{i-1} + every rule of the proposal that can be built (invalid rules are dropped).
    It is accepted iff its resolution rate is strictly higher than r_{i-1}'s, even if it breaks some
    previously passing files; otherwise nothing is accepted and the caller may ask the rule-gen LLM
    again. Results are memoized on (module, text).
    """
    memo: dict[tuple[str, str], tuple[bool, list]] = {}

    def _verify(mod: str, text: str) -> tuple[bool, list]:
        key = (mod, text)
        if key not in memo:
            ok, errs = verify_fn(mod, text)
            memo[key] = (bool(ok), list(errs or []))
        return memo[key]

    def _resolved(ruleset_dir: Path, row: dict) -> bool:
        rewritten, _, _ = apply_ruleset(row["source"], ruleset_dir, row.get("errors"))
        return _verify(row["module"], rewritten)[0]

    samples: list[dict] = []
    seen: set[str] = set()
    for row in [*failing_samples, *regression_samples]:
        if row["module"] not in seen:
            seen.add(row["module"])
            samples.append(row)
    regression_mods = {row["module"] for row in regression_samples}

    base = {row["module"]: _resolved(prev_dir, row) for row in samples}
    prev_breaks = sorted(m for m in regression_mods if not base[m])   # r_{i-1} already breaks these

    # Split the proposal into atomic rules; drop the ones that cannot be built at all.
    atoms: list[tuple[str, dict]] = []
    for key in _ATOM_KEYS:
        for r in proposal.get(key) or []:
            atoms.append((key, {key: [r]}))
    if isinstance(proposal.get("custom_fixers_py"), str) and proposal["custom_fixers_py"].strip():
        atoms.append(("custom_fixers_py", {"custom_fixers_py": proposal["custom_fixers_py"]}))
    valid: list[tuple[str, dict]] = []
    rejected: list[dict] = []
    tmp_probe = candidate_dir.parent / (candidate_dir.name + ".ab_probe")
    try:
        for kind, single in atoms:
            try:
                res = clone_and_extend_ruleset(prev_dir, tmp_probe, single)
                if not any(res["added"].values()):
                    rejected.append({"kind": kind, "rule": single,
                                     "reason": "invalid: malformed, unsafe or already in the ruleset"})
                    continue
                valid.append((kind, single))
            except Exception as exc:
                rejected.append({"kind": kind, "rule": single, "reason": f"invalid: {exc}"})

        cand = dict(base)
        if valid:
            clone_and_extend_ruleset(prev_dir, tmp_probe, _merge_atoms(valid))
            cand = {row["module"]: _resolved(tmp_probe, row) for row in samples}
    finally:
        if tmp_probe.exists():
            shutil.rmtree(tmp_probe)

    n = len(samples)
    base_ok, cand_ok = sum(base.values()), sum(cand.values())
    base_rate = base_ok / n if n else 0.0
    cand_rate = cand_ok / n if n else 0.0
    newly_resolved = sorted(m for m in cand if cand[m] and not base[m])
    newly_broken = sorted(m for m in cand if base[m] and not cand[m])
    accept = bool(valid) and cand_ok > base_ok
    if valid and not accept:
        rejected.extend({"kind": kind, "rule": single,
                         "reason": f"resolution_not_increased: {base_ok}/{n} -> {cand_ok}/{n}"}
                        for kind, single in valid)

    accepted_proposal = _merge_atoms(valid) if accept else {}
    result = clone_and_extend_ruleset(prev_dir, candidate_dir, accepted_proposal)
    return {
        "accepted": accepted_proposal,
        "rejected": rejected,
        "summary": result["summary"],
        "added": result["added"],
        "decision": "accepted" if accept else ("no_valid_rules" if not valid else "resolution_not_increased"),
        "samples": n,
        "resolved_before": base_ok,
        "resolved_after": cand_ok,
        "resolution_before": round(base_rate, 4),
        "resolution_after": round(cand_rate, 4),
        "newly_resolved": newly_resolved,
        "newly_broken": newly_broken,                          # allowed, as long as the rate goes up
        "newly_broken_previously_passing": sorted(set(newly_broken) & regression_mods),
        "prev_ruleset_breaks_passing": prev_breaks,
        "regression_tested": len(regression_samples),
        "verify_calls": len(memo),
    }
